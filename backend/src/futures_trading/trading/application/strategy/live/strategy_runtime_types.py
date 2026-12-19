"""CODE 回测运行时的共享类型与模块级常量。

从 ``strategy_runtime`` 原样搬出，类/常量定义不改；主模块、mixin 与测试统一
从这里导入，避免把类型与常量留在运行时的 facade 模块。``HISTORY_LIMIT`` /
``ROLL_ORDER_ID_PREFIXES`` 是 processes/backtest_service/scan 的公开契约。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction

HISTORY_LIMIT = 5000

# 回测换月两腿订单前缀：报告按这些 order_id 从 trade_log 汇总 roll_cost，
# 与 commission_total（含换月）区分分项与合计（成本设计 §7）。
ROLL_CLOSE_ORDER_PREFIX = "ROLL-C-"
ROLL_OPEN_ORDER_PREFIX = "ROLL-O-"
ROLL_ORDER_ID_PREFIXES = (ROLL_CLOSE_ORDER_PREFIX, ROLL_OPEN_ORDER_PREFIX)

# F-82：决策去重水位的持久化保留键（随 strategy_instances.state 保存）。
# 水位必须独立于用户 state 的普通键：用户 ctx.state 可被整体覆盖，但
# 本键在 runtime 内部独立维护，导出时再合并，避免用户代码误清空后重启重放。
WATERMARK_STATE_KEY = "__final_watermarks__"
# 实时 payload 缺 final 字段（旧发布端/坏消息）：fail-closed 不决策。
RISK_BAR_MISSING_FINAL = "BAR_SCHEMA_MISSING_FINAL"
# 同一 ts 的 final 重发内容不同：保留首个决策，写 P1 风险事件。
RISK_BAR_FINAL_CONFLICT = "BAR_FINAL_CONFLICT"
# tick 兜底的 provisional final（TQ 未到）：不决策、不写历史，等 TQ final。
RISK_BAR_PROVISIONAL_FINAL = "BAR_PROVISIONAL_FINAL"

# ---- F-82 A1-6b：PENDING 与跳空保护（设计 §1A.6/§1A.7）----
# 策略参数键：params.pending_gap = {"atr_mult": 1.0, "pct": 0.005}
PENDING_GAP_PARAM_KEY = "pending_gap"
# 全局默认（品种 gap_limits / 策略参数缺失时兜底）
DEFAULT_GAP_ATR_MULT = Decimal("1.0")
DEFAULT_GAP_PCT = Decimal("0.005")
# 无任何 final bar 时的兜底上限（D-82-10）；6b 只落库，过期判定在 6c。
PENDING_EXPIRY_DAYS = 10
# ATR14 口径固定为 Wilder（见 _wilder_atr14），不得与 _atr 的 SMA 混用。
ATR_PERIOD = 14

RISK_PENDING_GAP_EXCEEDED = "PENDING_GAP_EXCEEDED"
RISK_PENDING_GAP_UNVERIFIABLE = "PENDING_GAP_UNVERIFIABLE"
RISK_PENDING_STOP_INVALID = "PENDING_STOP_INVALID"
RISK_PENDING_CONTRACT_INVALID = "PENDING_CONTRACT_INVALID"
# INV-82-15：PENDING 快照账号与运行期绑定账号不一致（停机换账号后重启）
# 必须 fail-closed 不执行，写 P1 风险事件。
RISK_PENDING_ACCOUNT_MISMATCH = "PENDING_ACCOUNT_MISMATCH"
# 6c（D-82-8 A）：同向同合约保留最早，新信号只留观测，不静默丢弃。
RISK_PENDING_MERGED = "PENDING_MERGED"
# 6c（INV-82-16）：反向新信号替代旧 PENDING，旧记录置 SUPERSEDED。
RISK_PENDING_SUPERSEDED = "PENDING_SUPERSEDED"
# 6c（D-82-10）：超过 expires_at 仍无可执行首价，不执行。
RISK_PENDING_EXPIRED = "PENDING_NO_MARKET"
# 6c：PENDING 重建信号后 pipeline 拒绝/忽略（无订单），必须留审计/风险事件。
RISK_PENDING_REJECTED = "PENDING_REJECTED"
# W-MA-D：DRAINING 实例只允许减仓，不执行任何开仓/加仓（含旧 OPEN PENDING）。
RISK_PENDING_DRAINING_OPEN = "PENDING_DRAINING_OPEN"
# B-4（设计 §3）：换月后旧合约仍有活仓时旧价不得删除（删了 equity 会静默漏算），
# 必须留风险事件暴露「该腿未换」。
RISK_ROLL_OLD_PRICE_RETAINED = "ROLL_OLD_PRICE_RETAINED"
# B-6：换月裁决缺失/超时（>3 个信号 bar 周期）——fail-closed 只平旧不开新，
# 禁止臆测 HOLD（P1 风险事件）。
RISK_ROLL_VERDICT_MISSING = "RISK_ROLL_VERDICT_MISSING"
# B-6：CLOSE_ONLY 留痕（INFO，平旧腿是真实成交，含裁决快照）。
ROLL_CLOSE_ONLY_EVENT = "ROLL_CLOSE_ONLY"


@dataclass(frozen=True)
class RollPositionResult:
    """roll_position 结果（B-6）：分支与裁决快照，供事件行映射与报告归因。

    ``handled`` 是处理过的持仓桶数（与旧 int 返回值同义）；``close_only``
    表示本轮只平旧不开新（status=CLOSE_ONLY，不计入 roll_executed_count）；
    ``reason`` 区分 SIGNAL_EXIT / VERDICT_MISSING / VERDICT_STALE。
    """

    handled: int = 0
    close_only: bool = False
    reason: str = ""
    verdict_action: str | None = None
    verdict_direction: str | None = None
    verdict_ts: str | None = None


@dataclass(frozen=True)
class _PendingSignal:
    """沙箱内 PENDING 镜像（旧 worker 内存态；DB 唯一活动意图表为
    ``strategy_order_intents``，旧 pending 表已归档停写）。

    执行时除 ``first_price``/gap 证据外不得重算任何快照字段（INV-82-8）。
    """

    pending_id: str
    signal_id: str
    signal_reason: str
    symbol: str
    contract: str
    interval_minutes: int
    direction: Direction
    signal_ts: datetime
    signal_bar_close: Decimal
    atr14_at_signal: Decimal | None
    gap_atr_mult: Decimal
    gap_pct: Decimal
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    close_lots: int | None = None
    intent_hint: str = "UNKNOWN"
    account_id: int | None = None
    strategy_version_pk: int | None = None
    status: str = "PENDING"
    # 6c：DB 落库时冻结的创建/到期时间；None 表示历史镜像（不参与过期判定）。
    created_at: datetime | None = None
    expires_at: datetime | None = None

    def payload(self) -> dict[str, Any]:
        """回传父进程的创建快照（datetime/Decimal 由 JSON 编码转字符串）。"""
        return {
            "pending_id": self.pending_id,
            "signal_id": self.signal_id,
            "signal_reason": self.signal_reason,
            "symbol": self.symbol,
            "contract": self.contract,
            "interval_minutes": self.interval_minutes,
            "direction": self.direction.value,
            "intent_hint": self.intent_hint,
            "signal_ts": self.signal_ts.isoformat(),
            "signal_bar_close": str(self.signal_bar_close),
            "atr14_at_signal": (str(self.atr14_at_signal) if self.atr14_at_signal is not None else None),
            "gap_atr_mult": str(self.gap_atr_mult),
            "gap_pct": str(self.gap_pct),
            "stop_loss": str(self.stop_loss) if self.stop_loss is not None else None,
            "take_profit": str(self.take_profit) if self.take_profit is not None else None,
            "trailing_mode": self.trailing_mode,
            "trail_distance": (str(self.trail_distance) if self.trail_distance is not None else None),
            "close_lots": self.close_lots,
            "account_id": self.account_id,
            "strategy_version_pk": self.strategy_version_pk,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


@dataclass
class _LocalProtection:
    """回测/影子模式下的本地保护单（不落 PG）。"""

    parent_id: str
    instance_id: str
    contract: str
    symbol: str
    direction: Direction
    quantity: Decimal
    kind: str
    trigger: Decimal | None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    trail_reference: Decimal | None = None


class StrategyRuntimeError(Exception):
    """策略运行异常（supervisor 记录并进入恢复/重试）。"""
