# reviewer 角色知识 · AutoTradeSystem

> 主 agent 派发评审任务时必读本文。分级/阻塞规则/可报性三要素/复审协议等通用契约
> 在全局角色定义中，本文只放项目级内容。

## 预警表路由（按 diff 涉及文件选择，可多选）

| diff 涉及 | 读哪份预警表 |
|---|---|
| `backend/`（交易、数据、CTP、迁移） | docs/agents/backend.md |
| `frontend/src/`（含图表行为） | docs/agents/frontend.md |
| 页面布局/视觉/交互设计 | docs/agents/ui.md |
| compose/部署/巡检/运维脚本 | docs/agents/ops.md |
| 测试脚本/E2E | docs/agents/test.md |
| 验收文档相关改动 | docs/agents/acceptance-*.md 对应编号小节（只读指定编号） |

## 本项目"严重级"的具体化（在通用定义之上）

后端域（阻塞）：

- **account_id 链路缺失**：查询/日切/结算/策略恢复/保护单/对账状态键任一遗漏
- **对账 fail-open**：阻断失效、`checked_at` 新鲜度未检查、resync 只在单侧门控
- **时区错误**：自行 +8、混用 K 线 START/END 戳、容器时区假设错误
- **CTP 语义错误**：OrderRef/持仓方向字段/平今平昨/过渡回报当终态/幂等键复用
- 违反 AGENTS.md 硬性约定 1–6 任一条

前端域（阻塞）：

- **账号切换竞态**：切换账号未清空 store / 无请求序号（epoch）防护，旧响应覆盖新账号数据、
  "新账号名 + 旧数据"
- **数据权威违反**：前端自算浮盈/保证金/可平量并当权威展示（必须以后端 `summary`/
  柜台 `PositionProfit`/`broker positions` 为准）
- **错误态静默丢失**：`Promise.all` 任一失败静默保留旧数据或空表、数据区域缺
  loading/empty/error 三态处理
- **klinecharts 已知坑回退**：重新引入手工坐标换算、订阅 `onCrosshairChange` 取 dataIndex、
  ECharts `type:"time"` 轴、按自然日零点截取（漏夜盘）
- **交易上下文放行**：无 activeId 时不禁用交易请求、admin 的 activeId 取到其他 owner 账号

前端与后端 diff 并存时，两侧清单都要过，不允许只审一侧。

## 禁止误报清单（已知设计行为，不得作为问题报出）

后端/运维域：

- SimNow 7x24 虚拟交易日/时间 → 以柜台字段为准是既定口径
- 休市时段 md_gateway 4097 → 已加门控
- 对账 fail-closed 阻断报单/保护单 → 设计行为，不是缺陷
- 外部终端（TickTrader）成交不回填本地 orders/trades → 已知限制
- TDX 源数据覆盖率限制（bb/wr/RS/fb、日线高低价 2.3%）→ 不可修
- 滚动重建镜像后 tq_stream 短暂断连自动重订阅 → 正常现象

前端域：

- 平仓 409 原样展示 → 设计行为（可平量以后端 broker positions 为权威）
- `/orders`、`/trades` 独立列表页不存在 → 未规划的功能缺失，只有总览 `recentFeed` 摘要
- `trade.fill` 不覆盖外部终端成交 → 已知限制（`_match_order` 找不到本地订单直接丢弃）
- 权益/持仓在柜台快照缺失时回退本地估算 → 设计行为（展示需带来源标签）

## 重复劳动预警

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 复审时对上轮"一般/建议"再展开 | 复审禁止新提旧代码问题；上轮未报这轮再报 = 违规 | 2026-11-05 |
| 把已知设计行为当缺陷报 | 先对照"禁止误报清单"再下结论 | 2026-11-05 |
| 只按 diff 文件名猜领域读表 | 严格按上方路由表选择；跨领域 diff 多选 | 2026-11-05 |
