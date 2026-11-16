"""Strategy IR v1 契约包（校验/编译/预设展开，不含运行时求值）。"""

from __future__ import annotations

from .presets import PRESET_VERSION, expand_stage, preset_keys
from .validator import IR_COOLDOWN_KEYS, IR_RULE_KEYS, IR_TOP_KEYS, IrValidation, validate_ir

__all__ = [
    "IR_COOLDOWN_KEYS",
    "IR_RULE_KEYS",
    "IR_TOP_KEYS",
    "PRESET_VERSION",
    "IrValidation",
    "expand_stage",
    "preset_keys",
    "validate_ir",
]
