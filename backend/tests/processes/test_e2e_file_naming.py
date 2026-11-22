"""E2E spec 文件命名门禁。

E2E 文件名必须用页面/功能语义（如 ``symbol_layout_breakpoints.spec.ts``），
不得以批次号/需求号开头（历史代号：``b7_``、``b8_``、``f80_``、``f_iu_``、
``iu2_``、``ui_iu_``、``u15_``、``s02_``……）。代号文件名会随批次滚动失效，
导致复盘时无法从文件名定位被测功能。

新增 spec 必须通过本测试；失败时把文件重命名为语义名，不要豁免。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
E2E_DIR = ROOT / "frontend" / "tests" / "e2e"

# 批次/需求代号前缀：b7_/b8_、f80_、f_iu_、iu2_、ui_iu_、u15_、s02_ 等。
# 只匹配文件名开头，避免误伤 trade_detail、order_confirm 等语义名。
_CODE_PREFIX = re.compile(
    r"^(?:b\d+_|f\d+_|f_iu_|iu\d*_|ui_iu_|u\d+_|s\d+_|p\d+_)",
    re.IGNORECASE,
)

_HINT = "E2E 文件名请用页面/功能语义命名（如 symbol_layout_breakpoints.spec.ts），不要用批次号/需求号"


def _code_prefixed(names: list[str]) -> list[str]:
    return [name for name in names if _CODE_PREFIX.match(name)]


def test_no_e2e_spec_uses_batch_or_requirement_prefix() -> None:
    specs = sorted(path.name for path in E2E_DIR.glob("*.spec.ts"))
    assert specs, f"未找到 E2E spec：{E2E_DIR}"
    offenders = _code_prefixed(specs)
    assert not offenders, f"{_HINT}：{offenders}"


def test_naming_rule_detects_historical_code_names() -> None:
    historical = [
        "b7_foo.spec.ts",
        "b8_foo.spec.ts",
        "f80_foo.spec.ts",
        "f_iu_offline.spec.ts",
        "iu2_foo.spec.ts",
        "ui_iu_foo.spec.ts",
        "u15_layout.spec.ts",
        "s02_foo.spec.ts",
    ]
    assert _code_prefixed(historical) == historical


def test_naming_rule_allows_semantic_names() -> None:
    semantic = [
        "symbol_layout_breakpoints.spec.ts",
        "ui_regression_offline.spec.ts",
        "trade_detail.spec.ts",
        "order_confirm.spec.ts",
        "market_quotes.spec.ts",
    ]
    assert _code_prefixed(semantic) == []
