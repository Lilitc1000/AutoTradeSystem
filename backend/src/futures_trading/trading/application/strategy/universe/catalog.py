"""``GET /api/universe/catalog`` 只读元数据：组枚举/默认 policy/边界/资格映射来源。

不返回 default40 或任何静态默认名单；UNKNOWN 显式不可选。资格映射来自
``common.instrument_eligibility``（当前静态事实，effective_date=2026-11-15），
历史 PIT 限制在此显式说明。
"""

from __future__ import annotations

from typing import Any

from .....common import instrument_eligibility, instrument_registry
from ....domain.universe.policy import (
    AUTO_POLICY_DEFAULTS,
    ELIGIBILITY_GROUP_ORDER,
    MIN_AVG_TURNOVER_YUAN_MAX,
    MIN_AVG_TURNOVER_YUAN_MIN,
    WINDOW_TRADING_DAYS_MAX,
    WINDOW_TRADING_DAYS_MIN,
)

# 组展示标签：RETAIL 强调“无交易所适当性门槛”，不是账户可交易/已验资。
_GROUP_LABELS: dict[str, str] = {
    "RETAIL": "散户可做/无交易所适当性门槛",
    "GATE_100K": "10 万门槛（不校验账号权限）",
    "GATE_500K": "50 万门槛（不校验账号权限）",
}
_GROUP_NOTES: dict[str, str] = {
    "RETAIL": "未命中交易所验资/适当性门槛组；不校验账户真实交易权限",
    "GATE_100K": "交易所要求 10 万验资/适当性门槛；本功能不校验账号验资或权限",
    "GATE_500K": "交易所要求 50 万验资/适当性门槛；本功能不校验账号验资或权限",
}
_PIT_CAVEAT = (
    "资格映射自 2026-11-15 生效、合约乘数来自当前品种目录/内置表、注册表为当前 known_symbols()；"
    "用当前三者回测历史会带幸存者/资格/乘数偏差，v1 不提供 PIT 版本化目录。"
)


def catalog_payload() -> dict[str, Any]:
    """构建 catalog 响应（任意登录用户可读）。"""
    metadata = instrument_eligibility.eligibility_metadata()
    effective_dates = sorted({str(item["effective_date"]) for item in metadata if item.get("effective_date")})
    last_verified_dates = sorted({str(item["last_verified"]) for item in metadata if item.get("last_verified")})
    source_urls = sorted({str(item["source_url"]) for item in metadata if item.get("source_url")})
    groups: list[dict[str, Any]] = [
        {
            "value": group,
            "label": _GROUP_LABELS[group],
            "selectable": True,
            "note": _GROUP_NOTES[group],
        }
        for group in ELIGIBILITY_GROUP_ORDER
    ]
    groups.append(
        {
            "value": "UNKNOWN",
            "label": "数据不足",
            "selectable": False,
            "note": "资格映射缺失；永不进入自动跟踪候选",
        }
    )
    default_policy = {
        **AUTO_POLICY_DEFAULTS,
        "eligibility_groups": list(AUTO_POLICY_DEFAULTS["eligibility_groups"]),
    }
    return {
        "groups": groups,
        "default_policy": default_policy,
        "bounds": {
            "window_trading_days": {
                "min": WINDOW_TRADING_DAYS_MIN,
                "max": WINDOW_TRADING_DAYS_MAX,
            },
            "min_avg_turnover_yuan": {
                "min": MIN_AVG_TURNOVER_YUAN_MIN,
                "max": MIN_AVG_TURNOVER_YUAN_MAX,
            },
        },
        "eligibility": {
            "effective_date": effective_dates[-1] if effective_dates else None,
            "last_verified": last_verified_dates[-1] if last_verified_dates else None,
            "source_urls": source_urls,
            "rules": metadata,
        },
        "catalog": {
            "registered_count": len(instrument_registry.known_symbols()),
            "no_source_symbols_excluded": len(instrument_registry.NO_SOURCE_SYMBOLS),
            "pit_caveat": _PIT_CAVEAT,
        },
        "notes": {
            "eligibility_is_not_account_permission": "准入分组只表示交易所适当性门槛，不校验账户验资/交易权限",
            "dynamic_required_data": "自动跟踪所需数据为动态全量，不返回/不依赖默认品种名单",
            "pit_caveat": _PIT_CAVEAT,
        },
    }


__all__ = ["catalog_payload"]
