"""LIVE/IR 策略测试共用的最小 plan 与 IR 构造。

同一份 plan/IR 被 bar 选源、运行时、ctp_bars、live_core 等多个测试模块用作
``load_live_spec`` 输入；集中在这里避免逐文件复制，字段语义保持一致。
"""

from __future__ import annotations


def live_plan(*, summary: str = "规则 s1") -> dict[str, object]:
    """最小 STRATEGY_PLAN（单规则、1m 执行 / 15m 评估）。"""
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": summary,
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def live_ir(*, include_rule_symbols: bool = False) -> dict[str, object]:
    """与 :func:`live_plan` 配套的最小 IR（close > 0 时 OPEN LONG 1 手）。

    ``include_rule_symbols`` 为真时在规则内写 ``symbols=None``（表示继承全局
    universe），供明确覆盖该口径的测试复用。
    """
    rule: dict[str, object] = {
        "id": "s1",
        "enabled": True,
        "timeframes": ["15m"],
        "evaluate_on": ["15m"],
        "conditions": {
            "op": "CMP",
            "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
            "cmp": "GT",
            "right": {"kind": "CONST", "value": "0"},
        },
        "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
        "execution": {"mode": "next_open"},
        "cooldown": {
            "after_open_bars": 0,
            "after_close_bars": 0,
            "scope": "entry",
        },
        "params": {},
    }
    if include_rule_symbols:
        rule["symbols"] = None
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [rule],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }
