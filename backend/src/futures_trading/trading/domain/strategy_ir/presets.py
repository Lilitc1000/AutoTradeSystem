"""Stage preset 编译（B8-A）：把预设参数展开为 IR v1 规则。

预设只是**编译期便捷入口**（设计 §4.8）：保存时展开为 rules/conditions/
state_machine/actions，运行时不依赖本模块。展开必须是纯函数——同一
``preset + preset_version + params`` 的产物与 hash 完全一致，禁止时间/随机量。

v1 预设：``trend_pullback`` / ``breakout`` / ``mean_reversion``，版本均为 1。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..strategy_contract import (
    as_decimal,
    expect_int,
    expect_object,
    expect_string,
    fail,
    json_pointer,
    sha256_hex,
    timeframe_minutes,
)

PRESET_VERSION = 1


@dataclass(frozen=True)
class _PresetSpec:
    """预设元数据：默认参数 + 参数校验入口。"""

    key: str
    defaults: dict[str, Any]
    timeframes: tuple[str, ...]


_PRESETS: dict[str, _PresetSpec] = {
    "trend_pullback": _PresetSpec(
        key="trend_pullback",
        defaults={
            "entry_tf": "3m",
            "confirm_tf": "15m",
            "trend_tf": "60m",
            "fast": 20,
            "slow": 60,
            "atr": 14,
            "atr_mult": 2,
            "rr": 2,
        },
        timeframes=("entry_tf", "confirm_tf", "trend_tf"),
    ),
    "breakout": _PresetSpec(
        key="breakout",
        defaults={
            "entry_tf": "15m",
            "range_tf": "60m",
            "lookback": 20,
            "volume_mult": 1.5,
            "atr_mult": 2,
            "rr": 2,
        },
        timeframes=("entry_tf", "range_tf"),
    ),
    "mean_reversion": _PresetSpec(
        key="mean_reversion",
        defaults={
            "entry_tf": "3m",
            "mean_tf": "15m",
            "period": 20,
            "z_entry": 2,
            "atr_mult": 2,
            "rr": 2,
        },
        timeframes=("entry_tf", "mean_tf"),
    ),
}


def preset_keys() -> list[str]:
    """已注册预设（前端预览/文档使用）。"""
    return sorted(_PRESETS)


def expand_stage(
    stage: object,
    *,
    evaluation_timeframes: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """展开 ``stage`` 为规则列表，并返回 ``preset_ref``（不含时间/随机量）。"""
    obj = expect_object(
        stage,
        "/stage",
        code="IR_INVALID",
        allowed=frozenset({"preset", "preset_version", "params"}),
    )
    key = expect_string(obj.get("preset"), "/stage/preset", code="IR_INVALID")
    spec = _PRESETS.get(key)
    if spec is None:
        fail("IR_PRESET_NOT_FOUND", f"未知预设 {key!r}", "/stage/preset", preset=key)
    version = expect_int(obj.get("preset_version"), "/stage/preset_version", code="IR_PRESET_NOT_FOUND")
    if version != PRESET_VERSION:
        fail(
            "IR_PRESET_NOT_FOUND",
            f"预设 {key} 不存在版本 {version}",
            "/stage/preset_version",
            preset=key,
            version=version,
        )
    params = _resolve_params(key, spec, obj.get("params", {}), evaluation_timeframes)
    builder = {
        "trend_pullback": _build_trend_pullback,
        "breakout": _build_breakout,
        "mean_reversion": _build_mean_reversion,
    }[key]
    rules = [builder(params)]
    preset_ref = {
        "preset": key,
        "version": PRESET_VERSION,
        "params": dict(sorted(params.items())),
        "hash": sha256_hex({"preset": key, "version": PRESET_VERSION, "params": params}),
    }
    return rules, preset_ref


def _resolve_params(
    key: str,
    spec: _PresetSpec,
    raw: object,
    evaluation_timeframes: list[str],
) -> dict[str, Any]:
    """合并默认参数并逐项校验；未知参数/越界/周期未声明均 422。"""
    if raw is None:
        raw = {}
    provided = expect_object(
        raw,
        "/stage/params",
        code="IR_PARAM_INVALID",
        allowed=frozenset(spec.defaults),
    )
    params = {**spec.defaults, **provided}
    for name in spec.timeframes:
        value = expect_string(params.get(name), json_pointer("/stage/params", name), code="IR_PARAM_INVALID")
        if value not in evaluation_timeframes:
            fail(
                "IR_REFERENCE_UNKNOWN",
                f"预设周期 {value!r} 未在 timeframes.evaluation 中声明",
                json_pointer("/stage/params", name),
                timeframe=value,
            )
        params[name] = value
    for name in spec.defaults:
        if name in spec.timeframes:
            continue
        _require_number(params.get(name), json_pointer("/stage/params", name), name)
    if key == "trend_pullback":
        fast = _require_int(params["fast"], "/stage/params/fast", minimum=2)
        slow = _require_int(params["slow"], "/stage/params/slow", minimum=3)
        if fast >= slow:
            fail("IR_PARAM_INVALID", "fast 必须小于 slow", "/stage/params/fast")
        _require_int(params["atr"], "/stage/params/atr", minimum=2)
        _require_positive(params["atr_mult"], "/stage/params/atr_mult")
        _require_positive(params["rr"], "/stage/params/rr")
        _require_order(params["entry_tf"], params["confirm_tf"], "/stage/params/confirm_tf")
        _require_order(params["confirm_tf"], params["trend_tf"], "/stage/params/trend_tf")
    elif key == "breakout":
        _require_int(params["lookback"], "/stage/params/lookback", minimum=2)
        _require_positive(params["volume_mult"], "/stage/params/volume_mult")
        _require_positive(params["atr_mult"], "/stage/params/atr_mult")
        _require_positive(params["rr"], "/stage/params/rr")
        _require_order(params["entry_tf"], params["range_tf"], "/stage/params/range_tf")
    else:  # mean_reversion
        _require_int(params["period"], "/stage/params/period", minimum=2)
        _require_positive(params["z_entry"], "/stage/params/z_entry")
        _require_positive(params["atr_mult"], "/stage/params/atr_mult")
        _require_positive(params["rr"], "/stage/params/rr")
        _require_order(params["entry_tf"], params["mean_tf"], "/stage/params/mean_tf")
    return params


def _require_int(value: object, path: str, *, minimum: int) -> int:
    return expect_int(value, path, code="IR_PARAM_INVALID", minimum=minimum)


def _require_number(value: object, path: str, name: str) -> Decimal:
    parsed = as_decimal(value)
    if parsed is None:
        fail("IR_PARAM_INVALID", f"参数 {name} 必须是数值", path)
    return parsed


def _require_positive(value: object, path: str) -> Decimal:
    parsed = as_decimal(value)
    if parsed is None or parsed <= 0:
        fail("IR_PARAM_INVALID", "必须大于 0", path)
    return parsed


def _require_order(shorter: object, longer: object, path: str) -> None:
    if timeframe_minutes(str(shorter)) >= timeframe_minutes(str(longer)):
        fail("IR_PARAM_INVALID", "周期顺序必须由短到长", path)


def _indicator(name: str, params: dict[str, Any], tf: str) -> dict[str, Any]:
    return {"kind": "INDICATOR", "name": name, "params": params, "tf": tf, "offset": 0}


def _bar(field: str, tf: str) -> dict[str, Any]:
    return {"kind": "BAR_FIELD", "field": field, "tf": tf, "offset": 0}


def _cmp(left: dict[str, Any], op: str, right: dict[str, Any]) -> dict[str, Any]:
    return {"op": "CMP", "left": left, "cmp": op, "right": right}


def _stop(atr_mult: object, tf: str, *, atr_period: object | None = None) -> dict[str, Any]:
    stop: dict[str, Any] = {"kind": "ATR", "mult": atr_mult, "tf": tf}
    if atr_period is not None:
        stop["period"] = atr_period
    return stop


def _take_profit_from_rr(rr: object) -> dict[str, Any]:
    """预设统一使用 RR 止盈：距离 = 同一动作 stop 距离 × rr。"""
    return {"kind": "RR", "mult": rr}


def _rule(
    *,
    rule_id: str,
    timeframes: list[str],
    evaluate_on: list[str],
    conditions: dict[str, Any],
    actions: list[dict[str, Any]],
    params: dict[str, Any],
    state_machine: dict[str, Any] | None = None,
    cooldown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": rule_id,
        "enabled": True,
        "symbols": None,
        "timeframes": _ordered_timeframes(timeframes),
        "evaluate_on": evaluate_on,
        "conditions": conditions,
        "actions": actions,
        "execution": {"mode": "next_open"},
        "cooldown": cooldown or {"after_open_bars": 1, "after_close_bars": 1, "scope": "entry"},
        "params": params,
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
    return rule


def _ordered_timeframes(items: list[str]) -> list[str]:
    return sorted(dict.fromkeys(items), key=timeframe_minutes)


def _build_trend_pullback(params: dict[str, Any]) -> dict[str, Any]:
    """高周期趋势 + 低周期回踩确认 → 下一根开盘开多；ATR 硬止损。"""
    entry_tf = str(params["entry_tf"])
    confirm_tf = str(params["confirm_tf"])
    trend_tf = str(params["trend_tf"])
    fast = int(params["fast"])
    slow = int(params["slow"])
    atr_period = int(params["atr"])
    atr_mult = params["atr_mult"]
    confirm_ema = _indicator("ema", {"period": fast}, confirm_tf)
    conditions = {
        "op": "AND",
        "args": [
            _cmp(
                _indicator("ema", {"period": fast}, trend_tf),
                "GT",
                _indicator("ema", {"period": slow}, trend_tf),
            ),
            _cmp(_bar("close", entry_tf), "GT", confirm_ema),
        ],
    }
    state_machine = {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {"to": "ARMED", "when": _cmp(_bar("close", entry_tf), "GT", confirm_ema)},
                ]
            },
            "ARMED": {
                "on": [
                    {"to": "FLAT", "when": _cmp(_bar("close", entry_tf), "LT", confirm_ema)},
                    {
                        "to": "IN_POSITION",
                        "when": _cmp(_bar("close", entry_tf), "CROSS_OVER", confirm_ema),
                        "actions": [
                            {
                                "type": "OPEN",
                                "direction": "LONG",
                                "lots": "risk",
                                "stop": _stop(
                                    atr_mult, confirm_tf, atr_period=atr_period
                                ),
                                "take_profit": _take_profit_from_rr(params["rr"]),
                            }
                        ],
                    },
                ]
            },
            "IN_POSITION": {
                "on": [
                    {
                        "to": "FLAT",
                        "when": _cmp(
                            {"kind": "POSITION", "field": "quantity", "symbol": "self"},
                            "LTE",
                            {"kind": "CONST", "value": "0"},
                        ),
                    }
                ]
            },
        },
    }
    return _rule(
        rule_id="trend_pullback",
        timeframes=[entry_tf, confirm_tf, trend_tf],
        evaluate_on=[entry_tf],
        conditions=conditions,
        state_machine=state_machine,
        actions=[{"type": "CLOSE", "scope": "rule"}],
        params={},
    )


def _build_breakout(params: dict[str, Any]) -> dict[str, Any]:
    """高周期布林上沿 + 低周期放量突破 → 下一根开盘开多；ATR 硬止损。"""
    entry_tf = str(params["entry_tf"])
    range_tf = str(params["range_tf"])
    lookback = int(params["lookback"])
    volume_mult = params["volume_mult"]
    atr_mult = params["atr_mult"]
    conditions = {
        "op": "AND",
        "args": [
            _cmp(
                _bar("close", entry_tf),
                "GT",
                _indicator("boll", {"period": lookback, "std": 2, "band": "upper"}, range_tf),
            ),
            _cmp(
                {"kind": "VOLUME_RATIO", "tf": entry_tf, "period": lookback},
                "GT",
                {"kind": "CONST", "value": str(volume_mult)},
            ),
        ],
    }
    return _rule(
        rule_id="breakout",
        timeframes=[entry_tf, range_tf],
        evaluate_on=[entry_tf],
        conditions=conditions,
        actions=[
            {
                "type": "OPEN",
                "direction": "LONG",
                "lots": "risk",
                "stop": _stop(atr_mult, range_tf),
                "take_profit": _take_profit_from_rr(params["rr"]),
            }
        ],
        params={},
        cooldown={"after_open_bars": 2, "after_close_bars": 1, "scope": "entry"},
    )


def _build_mean_reversion(params: dict[str, Any]) -> dict[str, Any]:
    """偏离均值（布林下沿）+ 回归确认（回到中轨） → 下一根开盘开多。"""
    entry_tf = str(params["entry_tf"])
    mean_tf = str(params["mean_tf"])
    period = int(params["period"])
    z_entry = params["z_entry"]
    atr_mult = params["atr_mult"]
    lower = _indicator("boll", {"period": period, "std": z_entry, "band": "lower"}, mean_tf)
    middle = _indicator("boll", {"period": period, "std": z_entry, "band": "middle"}, mean_tf)
    conditions = {"op": "AND", "args": [_cmp(_bar("close", entry_tf), "LT", lower)]}
    state_machine = {
        "initial": "FLAT",
        "states": {
            "FLAT": {
                "on": [
                    {"to": "ARMED", "when": _cmp(_bar("close", entry_tf), "LT", lower)},
                ]
            },
            "ARMED": {
                "on": [
                    {
                        "to": "IN_POSITION",
                        "when": _cmp(_bar("close", entry_tf), "CROSS_OVER", middle),
                        "actions": [
                            {
                                "type": "OPEN",
                                "direction": "LONG",
                                "lots": "risk",
                                "stop": _stop(atr_mult, mean_tf),
                                "take_profit": _take_profit_from_rr(params["rr"]),
                            }
                        ],
                    }
                ]
            },
            "IN_POSITION": {
                "on": [
                    {
                        "to": "FLAT",
                        "when": _cmp(
                            {"kind": "POSITION", "field": "quantity", "symbol": "self"},
                            "LTE",
                            {"kind": "CONST", "value": "0"},
                        ),
                    }
                ]
            },
        },
    }
    return _rule(
        rule_id="mean_reversion",
        timeframes=[entry_tf, mean_tf],
        evaluate_on=[entry_tf],
        conditions=conditions,
        state_machine=state_machine,
        actions=[{"type": "CLOSE", "scope": "rule"}],
        params={},
    )


# 供测试/文档引用：预设编译不依赖运行时。
__all__ = [
    "PRESET_VERSION",
    "expand_stage",
    "preset_keys",
]
