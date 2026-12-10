"""回测适配器包：BacktestBroker + 时钟/行情重放/存储。

port-adapter 的回测侧（设计文档 7.2）：
- BacktestBroker：虚拟账户 + 模拟撮合（OrderPort 语义）
- backtest_store / timeline_store：权益曲线与时间线落盘

回测执行只走 IR 引擎与 CODE ``StrategyRuntime`` + ``MultiPeriodBacktestEngine``；
本包承载 broker/store 与扫描投递 client（``scan_client``），只依赖 ``common/``
与 domain。成本口径统一走 domain ``CostModel``。
"""
