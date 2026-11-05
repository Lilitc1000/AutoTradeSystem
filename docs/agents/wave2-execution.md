# Wave 2 执行矩阵（2026-11-04）

> 目的：小批次、增量评审、一次验收；避免全量重读/全量重跑/范围蔓延。
> 验收细节以 `docs/agents/acceptance-ctp-sync.md` 对应编号为准，本文只定批次、不变量与退出准则。

## 批次

| 批次 | 范围 | 依赖 |
|---|---|---|
| Wave 2-A | W2-01 读链路 account_id、W2-02 日切/结算/策略恢复隔离、W2-05 equity=Balance、W2-08 查询错误处理、W2-09 对账状态按账号、W2-10 318/331 数据确认 | W2-03/04 已 PASS |
| Wave 2-B | W2-06 MARKET 追价验收、W2-07 手续费、W2-11/12/13 CTP→本地回填通道 | Wave 2-A |
| Wave 3 | 前端账户上下文/切换/三态/来源/可平量/保护单与结算跟随账号 | Wave 2-A 接口契约 |

## 必须守住的不变量

1. `account_id` 全链路：Trade / DailyPnl / Settlement / Position 查询 / 策略恢复 / 保护单 / 对账状态，不得跨账号混算。
2. `equity = Balance`，`available = Available`；不得再把 Available 当权益。
3. 查询错误（`ErrorID != 0`）必须 fail-closed，不得当空快照覆盖本地；恢复后下一次成功才 ready。
4. 对账状态键按账号：`trade:reconcile:<account_id>`、`trade:reconcile:block:<account_id>`；旧全局键只做兼容读取，不作为唯一判定。
5. 318/331 保留两行、不合并、不迁移历史；只做数据确认与单激活操作约定。

## 环境约束（不重复发现）

- SimNow 7x24 的 `TradeDate/TradeTime` 可能是虚拟交易日/时间；今昨仓展示以柜台快照为准。
- 外部终端（TickTrader）可能不可用；W1-06/W2-13 的真实外部撤单/平仓前查询可标 BLOCKED。
- 历史 `orders/trades` 有修复前空值/legacy 行；验收用 `trade_date`/三件套口径，不用自然日猜。
- 真实 CTP 只验“外部不可模拟”的路径；确定性逻辑用单测/集成测试。

## 每批流程（硬约束）

1. 实现前先写 1 页设计：不变量、迁移、影响面、失败路径。
2. 只改本批范围；P1/P2 记录，不带入。
3. 实现后跑受影响测试 + R1 + R0 一次；不每轮全量。
4. reviewer 只审本批 diff + 上轮闭环；不做全量复审。
5. test 只测本批标准 + 受影响回归；真实 CTP 前先预检对账 `ok=true`。
6. 最多 2 轮修复；之后只修 P0 阻塞，其余记录并汇报。

## Wave 2-A 交付物

- migration：Trade.account_id、DailyPnl.account_id、Settlement.account_id（及必要的唯一键调整）；历史数据从 Order/实例/source 回填，无法回填的保留 NULL 并记录。
- 查询/投影/日切/结算/策略恢复全部带 account_id；补 A/B 双账号单测。
- `equity=Balance` 单测 + 结算快照修正。
- 查询错误 fail-closed 单测。
- 对账状态按账号 Redis/API + 单测。
- 318/331 SQL 证据 + 文档标注；不改历史。
- 输出：改动文件、测试名、R1/R0、migration、风险、下批建议。
