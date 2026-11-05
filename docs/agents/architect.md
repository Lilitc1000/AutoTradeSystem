# architect 角色知识 · AutoTradeSystem

> 主 agent 派发架构设计任务时必读本文。

## 本项目架构基线

- DDD + port-adapter：单一 domain 核心、双端口适配——回测与实盘共用策略/风控，设计不得破坏
- 五条设计原则见 AGENTS.md（fail-closed、策略与组合分层、显式状态、可观测即默认、数据只进不出）
- 既有重大决策见 docs/agents/product.md「重大架构决策」（多用户独立账号、每实例沙箱、
  318/331 两行保留单激活、equity=Balance、柜台快照权威等）；新设计与其冲突时列出交裁决

## 设计页产物惯例（本项目先例，沿用该形态）

- 先例：`docs/agents/acceptance-ctp-sync.md`（验收标准，按编号组织）+
  `docs/agents/wave2-execution.md`（批次矩阵：批次/不变量/环境约束/每批硬约束流程）
- 编号规则：验收标准 `W<wave>-<序号>`；批次 `Wave <N>-A/B/…`；每批独立可验收、
  只读指定小节（省 token）
- 项目期文档生命周期：闭环后由 product 沉淀永久教训进角色文件 → 删除文件（git 历史保留）
- 每批硬约束（从 Wave 2 实践固化）：实现前 1 页设计 → 只改本批范围 → 受影响测试 + R1 + R0
  一次 → reviewer 只审本批 diff → 最多 2 轮修复

## 高频设计陷阱（出设计页前逐条对照）

- **account_id 全链路**：Trade/DailyPnl/Settlement/Position 查询/策略恢复/保护单/对账状态键，
  缺任何一处就是跨账号混算 P0
- **时区**：容器 TZ=Asia/Shanghai，设计禁止出现自行 +8 的逻辑；K 线统一 tqsdk START 戳
- **fail-closed 优先**：查询错误/对账失败/凭证缺失一律阻断，禁止降级为空值或跳过
- **今昨仓口径**：以柜台快照为权威，本地投影差异只告警（SimNow 7x24 是虚拟交易日）
- **幂等性**：交易/日切/结算设计必须回答"重复执行会怎样"（幂等键/唯一索引/advisory lock）
- **外部终端不回填**：TickTrader 等外部成交不会自动进本地 trades，涉及对账的设计必须
  给出柜台查询通道

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 设计页只写 happy path | 失败路径是硬要求：每步失败行为必须显式，fail-closed 优先 | 2026-11-05 |
| 验收标准写成"功能正常" | 必须可执行可测试：命令/操作路径 + 判定 + 证据规范 | 2026-11-05 |
| 设计遗漏 account_id 维度 | 全链路核查：Trade/DailyPnl/Settlement/Position/恢复/保护单/对账键 | 2026-11-04 |
| 验收/批次文档全文读入 | 按编号小节读取；主 agent 只读节标题索引 | 2026-11-05 |
