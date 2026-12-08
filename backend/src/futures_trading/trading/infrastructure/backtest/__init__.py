"""回测适配器包：BacktestBroker + 时钟/行情重放/存储。

port-adapter 的回测侧（设计文档 7.2）：
- BacktestClock 实现 ClockPort：虚拟时钟，防未来函数的根基
- BacktestMarketData 实现 MarketDataPort：多品种时间轴重放
- BacktestBroker：虚拟账户 + 模拟撮合（OrderPort 语义）
- backtest_store / timeline_store：权益曲线与时间线落盘

G-08-H 起事件驱动主循环 ``BacktestEngine`` 上移
``application/strategy/backtest/engine.py``（回测/实盘共用策略语义）；
本包只保留 broker/clock/market_data/store，且只依赖 ``common/`` 与 domain。
成本口径统一走 domain ``CostModel``。
"""
