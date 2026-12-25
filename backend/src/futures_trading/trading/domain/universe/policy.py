"""自动跟踪品种范围（Rolling Universe）策略：常量、校验、规范化与 hash。

本模块是纯 domain 代码：只依赖标准库与 ``trading.domain.strategy_contract``，
不读写 DB/文件/时钟。STRATEGY_PLAN 与 Strategy IR 的 ``universe`` 都从这里取
同一套 auto policy 规范化结果，保证两种契约的 ``policy_hash`` 一致。

契约（设计 §2）：

- ``mode`` 必填，仅 ``symbols|auto_turnover``；
- static 形态固定 ``{"mode":"symbols","symbols":[...]}``，禁止出现任何 auto 字段；
- auto 仅允许 7 个键，缺省值在规范化时显式物化；
- 422 码：``UNIVERSE_POLICY_INVALID``（结构/未知字段/互斥）、
  ``UNIVERSE_GROUP_UNSUPPORTED``、``UNIVERSE_WINDOW_INVALID``、
  ``UNIVERSE_THRESHOLD_INVALID``。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..strategy_contract import (
    expect_object,
    fail,
    json_pointer,
    sha256_hex,
)

UNIVERSE_MODE_SYMBOLS = "symbols"
UNIVERSE_MODE_AUTO_TURNOVER = "auto_turnover"
UNIVERSE_MODES: tuple[str, ...] = (UNIVERSE_MODE_SYMBOLS, UNIVERSE_MODE_AUTO_TURNOVER)

# 对外可选准入分组（规范顺序固定，不随请求字段顺序变化）。
ELIGIBILITY_GROUP_ORDER: tuple[str, ...] = ("RETAIL", "GATE_100K", "GATE_500K")
DEFAULT_ELIGIBILITY_GROUPS: tuple[str, ...] = ("RETAIL",)

WINDOW_TRADING_DAYS_MIN = 1
WINDOW_TRADING_DAYS_MAX = 250
DEFAULT_WINDOW_TRADING_DAYS = 20

MIN_AVG_TURNOVER_YUAN_MIN = 1
MIN_AVG_TURNOVER_YUAN_MAX = 10**15
DEFAULT_MIN_AVG_TURNOVER_YUAN = 2_000_000_000

EVALUATION_AFTER_CLOSE = "after_close"
EFFECTIVE_NEXT_TRADING_DAY_FIRST_SESSION = "next_trading_day_first_session"
REMOVED_POLICY_EXIT_ONLY = "exit_only"

DEFAULT_EVALUATION = EVALUATION_AFTER_CLOSE
DEFAULT_EFFECTIVE = EFFECTIVE_NEXT_TRADING_DAY_FIRST_SESSION
DEFAULT_REMOVED_POLICY = REMOVED_POLICY_EXIT_ONLY

AUTO_UNIVERSE_KEYS = frozenset(
    {
        "mode",
        "eligibility_groups",
        "window_trading_days",
        "min_avg_turnover_yuan",
        "evaluation",
        "effective",
        "removed_policy",
    }
)
STATIC_UNIVERSE_KEYS = frozenset({"mode", "symbols"})
# static 形态中禁止出现的 auto 字段（含允许 auto 的所有非公共键）。
AUTO_ONLY_UNIVERSE_KEYS = frozenset(AUTO_UNIVERSE_KEYS - {"mode"})

AUTO_POLICY_DEFAULTS: dict[str, Any] = {
    "mode": UNIVERSE_MODE_AUTO_TURNOVER,
    "eligibility_groups": list(DEFAULT_ELIGIBILITY_GROUPS),
    "window_trading_days": DEFAULT_WINDOW_TRADING_DAYS,
    "min_avg_turnover_yuan": DEFAULT_MIN_AVG_TURNOVER_YUAN,
    "evaluation": DEFAULT_EVALUATION,
    "effective": DEFAULT_EFFECTIVE,
    "removed_policy": DEFAULT_REMOVED_POLICY,
}


def universe_mode(universe: object) -> str | None:
    """取 universe 的 mode（规范化前后均可）；非对象/缺 mode 返回 None。"""
    if isinstance(universe, Mapping):
        mode = universe.get("mode")
        if isinstance(mode, str):
            return mode
    return None


def is_auto_universe(universe: object) -> bool:
    """是否为 auto_turnover 形态的 universe。"""
    return universe_mode(universe) == UNIVERSE_MODE_AUTO_TURNOVER


def is_static_universe(universe: object) -> bool:
    """是否为 symbols 形态的 universe。"""
    return universe_mode(universe) == UNIVERSE_MODE_SYMBOLS


def normalize_auto_universe(
    value: object,
    path: str = "/universe",
    *,
    code: str = "UNIVERSE_POLICY_INVALID",
) -> dict[str, Any]:
    """校验并规范化 auto_turnover policy（缺省显式物化，键序固定）。

    ``code`` 是结构/未知字段/互斥错误码（PLAN/IR/预览可传入各自上下文）；
    组/窗口/金额错误码按设计 §2 固定为 ``UNIVERSE_*``，调用方据此返回 422。
    """
    raw = expect_object(value, path, code=code)
    if "symbols" in raw:
        fail(
            code,
            "auto_turnover 模式禁止 universe.symbols（auto 与 symbols 严格互斥）",
            json_pointer(path, "symbols"),
            symbols=raw["symbols"],
        )
    extra = sorted(set(raw) - AUTO_UNIVERSE_KEYS)
    if extra:
        fail(
            code,
            f"auto_turnover universe 不支持字段：{', '.join(extra)}",
            json_pointer(path, extra[0]),
            extra=extra,
        )
    mode = raw.get("mode")
    if mode != UNIVERSE_MODE_AUTO_TURNOVER:
        fail(
            code,
            "auto_turnover universe 的 mode 必须为 auto_turnover",
            json_pointer(path, "mode"),
            mode=mode,
        )

    groups = _normalize_eligibility_groups(raw.get("eligibility_groups", list(DEFAULT_ELIGIBILITY_GROUPS)), path)
    window = raw.get("window_trading_days", DEFAULT_WINDOW_TRADING_DAYS)
    _validate_int_range(
        window,
        json_pointer(path, "window_trading_days"),
        code="UNIVERSE_WINDOW_INVALID",
        minimum=WINDOW_TRADING_DAYS_MIN,
        maximum=WINDOW_TRADING_DAYS_MAX,
        label="window_trading_days",
    )
    threshold = raw.get("min_avg_turnover_yuan", DEFAULT_MIN_AVG_TURNOVER_YUAN)
    _validate_int_range(
        threshold,
        json_pointer(path, "min_avg_turnover_yuan"),
        code="UNIVERSE_THRESHOLD_INVALID",
        minimum=MIN_AVG_TURNOVER_YUAN_MIN,
        maximum=MIN_AVG_TURNOVER_YUAN_MAX,
        label="min_avg_turnover_yuan",
    )
    evaluation = raw.get("evaluation", DEFAULT_EVALUATION)
    _validate_fixed_choice(
        evaluation,
        json_pointer(path, "evaluation"),
        code=code,
        expected=DEFAULT_EVALUATION,
        allowed=(DEFAULT_EVALUATION,),
    )
    effective = raw.get("effective", DEFAULT_EFFECTIVE)
    _validate_fixed_choice(
        effective,
        json_pointer(path, "effective"),
        code=code,
        expected=DEFAULT_EFFECTIVE,
        allowed=(DEFAULT_EFFECTIVE,),
    )
    removed_policy = raw.get("removed_policy", DEFAULT_REMOVED_POLICY)
    _validate_fixed_choice(
        removed_policy,
        json_pointer(path, "removed_policy"),
        code=code,
        expected=DEFAULT_REMOVED_POLICY,
        allowed=(DEFAULT_REMOVED_POLICY,),
    )
    return {
        "mode": UNIVERSE_MODE_AUTO_TURNOVER,
        "eligibility_groups": groups,
        "window_trading_days": int(window),
        "min_avg_turnover_yuan": int(threshold),
        "evaluation": str(evaluation),
        "effective": str(effective),
        "removed_policy": str(removed_policy),
    }


def _normalize_eligibility_groups(value: object, path: str) -> list[str]:
    group_path = json_pointer(path, "eligibility_groups")
    if not isinstance(value, list):
        fail("UNIVERSE_POLICY_INVALID", "eligibility_groups 必须是数组", group_path)
    if not value:
        fail("UNIVERSE_POLICY_INVALID", "eligibility_groups 不能为空（至少选择一个准入分组）", group_path)
    seen: set[str] = set()
    for index, item in enumerate(value):
        item_path = json_pointer(group_path, index)
        if not isinstance(item, str) or item.strip() not in ELIGIBILITY_GROUP_ORDER:
            fail(
                "UNIVERSE_GROUP_UNSUPPORTED",
                f"不支持的准入分组 {item!r}；只允许 {', '.join(ELIGIBILITY_GROUP_ORDER)}（UNKNOWN 不可选）",
                item_path,
                group=item,
            )
        seen.add(item.strip())
    return [group for group in ELIGIBILITY_GROUP_ORDER if group in seen]


def _validate_int_range(
    value: object,
    path: str,
    *,
    code: str,
    minimum: int,
    maximum: int,
    label: str,
) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        fail(code, f"{label} 必须是整数", path, value=value)
    if value < minimum or value > maximum:
        fail(code, f"{label} 必须在 {minimum}..{maximum} 区间", path, value=value)


def _validate_fixed_choice(
    value: object,
    path: str,
    *,
    code: str,
    expected: str,
    allowed: tuple[str, ...],
) -> None:
    if not isinstance(value, str) or value not in allowed:
        fail(code, f"当前只支持 {expected}", path, value=value)


def universe_policy_hash(normalized_universe: object) -> str:
    """``policy_hash = sha256_hex(canon_json(normalized_universe))``。"""
    return sha256_hex(normalized_universe)


def auto_universe_policy(plan: object) -> dict[str, Any] | None:
    """从（规范化）PLAN 取 auto policy；static/非法形态返回 None。"""
    if not isinstance(plan, Mapping):
        return None
    universe = plan.get("universe")
    if is_auto_universe(universe) and isinstance(universe, Mapping):
        return dict(universe)
    return None


def plan_universe_mode(plan: object) -> str | None:
    """PLAN 的 universe 模式（auto_turnover/symbols/None）。"""
    if not isinstance(plan, Mapping):
        return None
    return universe_mode(plan.get("universe"))


def dynamic_required_data_for_plan(plan: object) -> bool:
    """auto PLAN 的所需数据是动态的：调用方不得把空 required_data 当“无需数据”。"""
    return plan_universe_mode(plan) == UNIVERSE_MODE_AUTO_TURNOVER


def instance_universe_mode(plan_snapshot: object, runtime_config: object = None) -> str | None:
    """实例 universe 模式：PLAN 快照优先，其次 runtime_config.universe，最后 None。

    静态实例（含旧行）返回 ``symbols``；auto 实例返回 ``auto_turnover``；
    LEGACY/无快照返回 None（由调用方按不适用/旧行处理）。
    """
    mode = plan_universe_mode(plan_snapshot)
    if mode in UNIVERSE_MODES:
        return mode
    if isinstance(runtime_config, Mapping):
        universe = runtime_config.get("universe")
        mode = universe_mode(universe)
        if mode in UNIVERSE_MODES:
            return mode
        direct = runtime_config.get("mode")
        if isinstance(direct, str) and direct in UNIVERSE_MODES:
            return direct
    return None


__all__ = [
    "AUTO_ONLY_UNIVERSE_KEYS",
    "AUTO_POLICY_DEFAULTS",
    "AUTO_UNIVERSE_KEYS",
    "DEFAULT_ELIGIBILITY_GROUPS",
    "DEFAULT_EFFECTIVE",
    "DEFAULT_EVALUATION",
    "DEFAULT_MIN_AVG_TURNOVER_YUAN",
    "DEFAULT_REMOVED_POLICY",
    "DEFAULT_WINDOW_TRADING_DAYS",
    "ELIGIBILITY_GROUP_ORDER",
    "EVALUATION_AFTER_CLOSE",
    "EFFECTIVE_NEXT_TRADING_DAY_FIRST_SESSION",
    "MIN_AVG_TURNOVER_YUAN_MAX",
    "MIN_AVG_TURNOVER_YUAN_MIN",
    "REMOVED_POLICY_EXIT_ONLY",
    "STATIC_UNIVERSE_KEYS",
    "UNIVERSE_MODES",
    "UNIVERSE_MODE_AUTO_TURNOVER",
    "UNIVERSE_MODE_SYMBOLS",
    "WINDOW_TRADING_DAYS_MAX",
    "WINDOW_TRADING_DAYS_MIN",
    "auto_universe_policy",
    "dynamic_required_data_for_plan",
    "instance_universe_mode",
    "is_auto_universe",
    "is_static_universe",
    "normalize_auto_universe",
    "plan_universe_mode",
    "universe_mode",
    "universe_policy_hash",
]
