"""strategy_core：策略引擎进程。

作为 supervisor 从 PG 加载活动 StrategyInstance，只接受 IR/CODE：
冻结快照/持仓/状态预热后订阅 Redis md.bar.*；CODE 每实例一个 bwrap
``live_sandbox_worker``，IR 在父进程按冻结快照求值。崩溃由 compose 重启后
自动恢复（只恢复，不要求用户重配）；LEGACY/NULL 只读并停止。

B-015：用户实例只支持 SIM/LIVE；BACKTEST 仅回测内部使用，不写入用户实例。

LF5-C：本模块保留 ``StrategySupervisor`` 的实例状态与组合根，方法按职责
拆到同目录 mixin（lifecycle/bars/gate/orders/state/binding），单向依赖
``types <- helpers <- mixins <- 主模块``，方法体逐字迁移、行为不变。
"""

from __future__ import annotations

import argparse
import asyncio

from ..trading.application.roll import RollBook
from ..trading.application.strategy.live.strategy_live_bar_source import LiveBarSelector
from ..trading.application.strategy.live.strategy_live_runtime import LiveRollAdjuster
from .base import ProcessBase
from .strategy_core_bars import StrategyBarsMixin
from .strategy_core_binding import StrategyBindingMixin
from .strategy_core_gate import StrategyGateMixin
from .strategy_core_lifecycle import StrategyLifecycleMixin
from .strategy_core_orders import StrategyOrdersMixin
from .strategy_core_state import StrategyStateMixin
from .strategy_core_universe import StrategyUniverseMixin


class StrategySupervisor(
    StrategyLifecycleMixin,
    StrategyBarsMixin,
    StrategyGateMixin,
    StrategyOrdersMixin,
    StrategyStateMixin,
    StrategyUniverseMixin,
    StrategyBindingMixin,
    ProcessBase,
):
    """从 PG 加载全部活动 IR/CODE 实例（CODE 每实例一个 bwrap worker）。"""

    name = "strategy_core"

    def __init__(self) -> None:
        super().__init__()
        # C2：同一实例的 bar/回执/monitor 协程会并发 flush；每实例一把锁
        # 串行化“drain + 快照 + 落库”，避免旧快照后写覆盖新状态/复活 FLAT。
        self._live_flush_locks: dict[str, asyncio.Lock] = {}
        # Redis 当前态必须反映 DB 权威状态（DRAINING/STOPPED），
        # 由 monitor 每 5s 刷新；没有 bar 的时段也靠它续 90s TTL。
        self._live_status: dict[str, str] = {}
        # 绑定账号仅 retained（非 active）时只减仓；monitor 的 DB 状态是
        # RUNNING，不能被它覆盖成可开仓。
        self._live_retained_only: dict[str, bool] = {}
        # 历史新鲜度门禁 WARNING 限频：instance_id -> (上次原因, monotonic 时刻)。
        self._live_history_stale_log: dict[str, tuple[str, float]] = {}
        # CTP-C：每实例的 LIVE bar 选源器；monitor 用它判定无 bar 暂停。
        self._live_bar_selectors: dict[str, LiveBarSelector] = {}
        # 路 A（Q3③/Q4）：实盘指标窗口后复权。事件文件是唯一事实源，因子
        # 不持久化；文件缺失/损坏 fail-closed 为「不平移 + WARNING」，
        # 禁止静默用原始价装作已复权。
        self._live_roll_book: RollBook | None = None
        self._live_roll_book_loaded = False
        self._live_roll_adjusters: dict[str, dict[str, LiveRollAdjuster]] = {}
        # C 批：auto 实例预置签名（pending/block 变化才重启，E 应用/释放原地生效）。
        self._live_universe_signatures: dict[str, tuple[object, ...] | None] = {}
        # auto 实例并发重启上限：同一实例连续重启过多时退避，交由重试机制。
        self._live_universe_restart_budget: dict[str, int] = {}


def main() -> None:
    """运行 supervisor（唯一运行模式：从 PG 加载 SIM/LIVE 用户实例）。"""
    parser = argparse.ArgumentParser(description="策略引擎 supervisor")
    parser.add_argument("--from-db", action="store_true", help="从 PG 加载活动策略实例（部署兼容参数）")
    parser.parse_args()
    StrategySupervisor().run()


if __name__ == "__main__":
    main()
