"""E2E / seed 文件命名门禁。

后端 seed 脚本与前端 E2E spec 的文件名必须用页面/功能语义
（如 ``seed_e2e_account_runtime.py``、``symbol_layout_breakpoints.spec.ts``），
不得使用批次号/需求号/内部代号（历史代号：``wmae``、``b7``、``b8``、``f80``、
``iu2``、``ui_iu``、``f_iu``、``s02``……）。代号文件名会随批次滚动失效，
导致复盘时无法从文件名定位被测功能。

覆盖范围：
- ``frontend/tests/e2e/*.spec.ts``：检查文件名开头的代号前缀；
- ``backend/scripts/seed/*.py``：检查文件名任意位置出现的代号 token。

新增文件必须通过本测试；失败时把文件重命名为语义名，不要豁免。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
E2E_DIR = ROOT / "frontend" / "tests" / "e2e"
SEED_DIR = ROOT / "backend" / "scripts" / "seed"

# 批次/需求代号前缀（spec 文件名开头）：b7_/b8_、f80_、f_iu_、iu2_、ui_iu_、u15_、s02_ 等。
# 只匹配文件名开头，避免误伤 trade_detail、order_confirm 等语义名。
_CODE_PREFIX = re.compile(
    r"^(?:b\d+_|f\d+_|f_iu_|iu\d*_|ui_iu_|u\d+_|s\d+_|p\d+_)",
    re.IGNORECASE,
)

# 代号 token（seed 文件名任意位置）：以 _ / . / 文件首尾为边界，避免误伤
# account_runtime、trading_data 等语义词。
_CODE_TOKEN = re.compile(
    r"(?:^|_)(?:wmae|b\d+|f\d+|f_iu|iu\d*|ui_iu|u\d+|s\d+|p\d+)(?=[._]|$)",
    re.IGNORECASE,
)

_HINT_SPEC = "E2E 文件名请用页面/功能语义命名（如 symbol_layout_breakpoints.spec.ts），不要用批次号/需求号"
_HINT_SEED = "seed 文件名请用功能语义命名（如 seed_e2e_account_runtime.py），不要用内部代号（wmae/b7/f80/iu2 等）"


def _code_prefixed(names: list[str]) -> list[str]:
    return [name for name in names if _CODE_PREFIX.match(name)]


def _code_tokened(names: list[str]) -> list[str]:
    return [name for name in names if _CODE_TOKEN.search(name)]


def test_no_e2e_spec_uses_batch_or_requirement_prefix() -> None:
    specs = sorted(path.name for path in E2E_DIR.glob("*.spec.ts"))
    assert specs, f"未找到 E2E spec：{E2E_DIR}"
    offenders = _code_prefixed(specs)
    assert not offenders, f"{_HINT_SPEC}：{offenders}"


def test_no_seed_script_uses_internal_code_token() -> None:
    seeds = sorted(path.name for path in SEED_DIR.glob("*.py"))
    assert seeds, f"未找到 seed 脚本：{SEED_DIR}"
    offenders = _code_tokened(seeds)
    assert not offenders, f"{_HINT_SEED}：{offenders}"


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


def test_naming_rule_detects_code_tokens_in_seed_names() -> None:
    historical = [
        "seed_e2e_wmae.py",
        "seed_b7_foo.py",
        "seed_f80_flow.py",
        "seed_iu2_thing.py",
        "seed_ui_iu_flow.py",
        "seed_s02_cases.py",
    ]
    assert _code_tokened(historical) == historical


def test_naming_rule_allows_semantic_names() -> None:
    semantic = [
        "symbol_layout_breakpoints.spec.ts",
        "ui_regression_offline.spec.ts",
        "trade_detail.spec.ts",
        "order_confirm.spec.ts",
        "market_quotes.spec.ts",
    ]
    assert _code_prefixed(semantic) == []


def test_naming_rule_allows_semantic_seed_names() -> None:
    semantic = [
        "seed_e2e_account_runtime.py",
        "seed_e2e_user.py",
        "seed_e2e_trading_data.py",
        "seed_e2e_cost_history.py",
    ]
    assert _code_tokened(semantic) == []
