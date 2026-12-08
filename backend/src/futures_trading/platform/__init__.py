"""平台层通用运行时设施：进程沙箱与跨进程协议。

本包只放与业务域无关的根级平台能力，当前包含：

- ``sandbox``：bwrap 沙箱子进程、资源限制与命令构造；
- ``sandbox_protocol``：沙箱 worker 的 Bar / 成交回报 JSON 协议；
- ``validation_protocol``：dry-run 校验 worker 的 Redis 协议。

用户策略公开 API ``futures_trading.strategy_sdk`` 保持顶层，不迁入本包；本包模块
不得反向依赖 application/router/processes，避免平台层携带业务规则。
"""
