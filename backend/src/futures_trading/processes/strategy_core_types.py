"""strategy_core 共享常量与类型别名。

从 ``processes/strategy_core.py`` 拆出（LF5-C），只放多个 mixin 共用的
状态集合、频道前缀、超时/心跳常量与 ``LiveRuntime`` 联合类型；日志 logger
保持 canonical 名称 ``futures_trading.processes.strategy_core``，避免拆分后
日志通道改名。
"""

from __future__ import annotations

import logging

from ..trading.application.strategy import DRAINING_STATUS
from ..trading.application.strategy.live.strategy_live_bar_source import LIVE_CTP_BAR_GRACE_SECONDS
from ..trading.application.strategy.live.strategy_live_runtime import CodeLiveRuntime, IrLiveRuntime

logger = logging.getLogger("futures_trading.processes.strategy_core")

LIVE_ACTIVE_STATUSES = {"STARTING", "RECOVERING", "RUNNING", DRAINING_STATUS}
# CTP-C：LIVE 策略消费的源频道（canonical ``md.bar.*`` 由 tq_stream 发布，
# 策略侧必须保留 source 才能区分 CTP/TQ 回退）。
CTP_SOURCE_CHANNEL_PREFIX = "md.bar.ctp"
TQ_SOURCE_CHANNEL_PREFIX = "md.bar.tq"
# 无可用 final 超过「宽限 + 2s」即暂停该品种新 OPEN（设计 §7.2）。
# 不能按 2 个执行周期等待：单根 final 缺失必须立即止血，而不是顺延一根。
BAR_AVAILABILITY_TIMEOUT_SECONDS = LIVE_CTP_BAR_GRACE_SECONDS + 2.0
AUDIT_BAR_LATE_SOURCE = "strategy.bar_late_source_dropped"
# C2：LIMIT 未立即成交时 trade_gateway 返回 PARTIAL 并保留挂单；超过该时限
# 仍无成交/终态回执（trade.fill / status）的 EXECUTING 置 UNKNOWN，禁止
# 永久 EXECUTING。5 分钟覆盖跨小节/开盘集合竞价后的迟到回报；UNKNOWN 仍
# 阻止重复开仓，迟到成交仍可回填。
LIVE_ORDER_ACK_TIMEOUT_SECONDS = 300.0
# 恢复保护期每 30s 复核订单/柜台一致性；Redis 当前态每 10s 续写
# （TTL 90s，覆盖无 bar 的收盘/夜盘间隔）。
LIVE_RECOVERY_RETRY_SECONDS = 30.0
LIVE_STATE_HEARTBEAT_SECONDS = 10.0
LiveRuntime = IrLiveRuntime | CodeLiveRuntime

# P0 运行期账号绑定：下单/执行窗口前校验订阅账号未离线。
ACCOUNT_BINDING_CHANGED_RULE = "STRATEGY_ACCOUNT_BINDING_CHANGED"
