"""账号环境判定（B-014 / INV-87-12/18）：全项目唯一实现。

``environment`` 是账号上显式声明的三态值（LIVE/SIM/UNKNOWN），由用户通过
账号 API 选择，服务端归一化后落库。出口与账号视图都只能通过本模块计算：

- ``effective_environment``：只有显式 ``SIM`` 才按 SIM，其余（LIVE/UNKNOWN/
  空/非法/读取失败）一律按 LIVE——fail-closed，禁止默认 SIM 或默认放行。
- ``environment_warning``：声明 SIM 但 ``broker_id`` 不在 ``SIM_BROKER_HINT_IDS``
  时只产生提示码，不改变判定、不拒绝、不降级（D-87-9=A）。

纯枚举与归一化已下沉 ``common.account_environment``（G-08-B0）；本模块只保留
fail-closed 业务判定，C 批再收敛到 account 包。

禁止用 ``md_front``/``trade_front``/账号名称推断环境；前置只用于连接与展示。
"""

from __future__ import annotations

from ....common import account_environment as _kernel_env

# SimNow/TTS 常见仿真运营商编码；仅用于 UI/审计/日志提示，不参与判定（D-87-9=A）。
SIM_BROKER_HINT_IDS = frozenset({"9999"})
BROKER_NOT_IN_SIM_HINTS = "BROKER_NOT_IN_SIM_HINTS"


def effective_environment(raw: object) -> str:
    """出口实际判定值：显式 SIM → SIM，其他任何情况 → LIVE（fail-closed）。"""
    return (
        _kernel_env.ENVIRONMENT_SIM
        if _kernel_env.normalize_environment(raw) == _kernel_env.ENVIRONMENT_SIM
        else _kernel_env.ENVIRONMENT_LIVE
    )


def environment_warning(raw: object, broker_id: object) -> str | None:
    """声明 SIM 但 broker 不在仿真提示集合 → 提示码；不改变任何权限结论。"""
    broker = str(broker_id or "").strip()
    if _kernel_env.normalize_environment(raw) == _kernel_env.ENVIRONMENT_SIM and broker not in SIM_BROKER_HINT_IDS:
        return BROKER_NOT_IN_SIM_HINTS
    return None


__all__ = [
    "BROKER_NOT_IN_SIM_HINTS",
    "SIM_BROKER_HINT_IDS",
    "effective_environment",
    "environment_warning",
]
