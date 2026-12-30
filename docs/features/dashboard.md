# 交易工作台（/dashboard）功能基线

> 需求状态见 `docs/features/requirements/current.md`；待办/阻塞见 `docs/backlog.md`。
> 本文只描述当前行为契约（入口/规则/数据来源/边界/已知限制）；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 功能描述

`/dashboard` 是登录后的默认主页与交易工作台：顶部为账号上下文与六项资金摘要，下方为
五个 Tab——**持仓（默认）/ 挂单 / 委托 / 成交 / 保护单**。每 Tab 独立分页（20/50/100，
默认 20）与筛选；切 Tab 保留各自状态，账号/owner 切换重置全部状态。持仓表只读，
行点击/详情图标进入 `/market/:symbol`；平仓入口仍在品种详情 `OrderPanel`。

**数据来源**

- 账号上下文：`GET /api/accounts`（tradeAccounts store）；`activeId` 决定后续请求的 `account_id`。
  无 `activeId` 时不发交易类请求，资金与所有 Tab 进入空态。admin 查看他人 owner 时为只读，
  数据按 `owner_id` 聚合。
- 资金摘要：`GET /api/trading/account-summary`；`source=BROKER/LOCAL` 与逐字段来源、
  快照时间、陈旧提示沿用 F-97/U-01 口径，前端不自行计算权威金额。
- 持仓：`GET /api/trading/positions?page&limit`；响应 `total/page/limit`，`source=BROKER`
  时来自柜台快照，否则本地投影；浮盈浮亏渲染后端 `float_pnl`/`float_pnl_source`。
  排序由后端固定（合约 ASC、LONG 先于 SHORT、再按账号/来源/实例稳定键）。
- 挂单：`GET /api/trading/orders?open=true&page&limit`（后端过滤活动单）；撤单/改价改量
  二次确认，成功后静默刷新当前页；失败保留旧值并给中文原因（504/502 补偿语义不变）。
  行右侧「详情」只读打开 `OrderDetailModal`，**只读作用域也可用**，不改变撤单/改价语义。
  活动挂单支持多选与“撤所选”/“撤全部”：确认框显示真实笔数与范围；“撤全部”在已应用合约筛选时只撤该合约，未筛选才撤账号全部活动挂单，绝不使用当前页冒充全量。选择仅覆盖当前页勾选订单，`order_ids` 不传空数组；返回 202 只提示“已提交、等待柜台确认”，随后刷新，不能当作已撤销。批量撤单成功后若账号原为“正常”，后端会切到“暂停新开仓”且不自动恢复，前端在确认框说明需到顶栏“交易保护”恢复；失败保留可读原因与选择。只读查看或无激活账号时不渲染选择列/禁用批量按钮，逐行撤单/改价仍受原权限约束。
- 委托：`GET /api/trading/orders?page&limit`（全部订单历史，含活动单），**只读**：
  支持状态/合约/方向/开平筛选与只读订单详情；不渲染撤单/改价按钮、不发写请求。
- 成交：`GET /api/trading/trades?page&limit`；默认时间范围=今日（本地日 CST）
  00:00:00.000–23:59:59.999，按本地自然日计算后以 UTC ISO（带 `Z`）发送；
  可自定义起止，起>止前端拦截且不发请求；支持合约/方向/开平筛选。
- 保护单：`GET /api/protective-orders?page&limit`（唯一管理入口）；统计/筛选/新建/编辑/
  撤销/OCO 组改价/触发来源/换月标记/策略单只读沿用旧页能力。行右侧「详情」打开只读
  保护单详情（关键字段缺失显示「未知」），策略维护/旧 trailing/只读作用域均可打开。
- 实时更新：订阅 `trade.fill.acct.<id>` / `trade.order.status.acct.<id>`；事件到达后 account
  store 静默刷新并递增 `refreshToken`，已加载 Tab 静默刷新当前页（不重置 page/limit/筛选）；
  另有 15s 兜底轮询。保护单无 SSE，按 Tab 激活/手动刷新拉取。

**K 线定位（工作台内抽屉）**

- 成交行右侧「K 线」图标打开抽屉：不跳路由、不写 URL、不产生 history；URL 保持 `/dashboard`。
- 抽屉内 `KLineChart` 复用详情页组件；周期默认 `day`，与 `/market/:symbol` 详情页共享
  同一 `localStorage` key `ats.market.interval.v1` 和后端可用周期集合（含 4h）；无存储、
  读取异常、非法值一律降级 `day`；打开抽屉/切换成交沿用当前共享周期不重置，详情↔抽屉
  双向联动；不写 URL/history；bars 按目标成交
  `symbol` 拉取（上限 2000 根），成交按目标 `contract` 拉最近 500 笔（达上限明确提示）。
- 同 `(contract, bar_ts)` 多成交聚合成一个标记（聚合仅抽屉启用；SymbolView/回测维持逐笔）；
  点标记弹出该 bar 成交列表，目标成交高亮并滚动可见，点列表项打开成交详情。
- 定位用 `alignTradeTsToBar`/`locateTradeBar` 对齐到「不晚于成交时间的最后一根 bar」并传
  `focusTs`；目标早于当前数据范围时提示并定位最近首根，不把成交钉到图外。
- 抽屉内保护线只读、不可拖；关闭抽屉销毁 K 线实例，保留 Tab/页码/筛选/行高亮；
  切 Tab、翻页、改筛选、切账号时清除行高亮。

**页面联动**

- 顶栏 `AccountSwitcher` 切换账号；切换时清空旧数据并广播 `trade-account-changed`，
  工作台重置分页/筛选/抽屉并按新 `activeId` 刷新。
- 顶栏内嵌“交易保护”状态与预警；其账号切换重置、新风险事件去重/未读徽标、控制弹层和阈值设置入口见 `global-shell.md` 与 `system-trading.md`「交易保护（Trade Guard）」。
- 持仓行点击/详情图标进入 `/market/:symbol`；工作台不提供行内平仓。
- 保护单 Tab 是唯一用户管理入口；`/protective-orders` 深链直接 404；下单面板开仓附带的
  止损/止盈仍在（创建入口，不是管理页）。
- 无激活账号/账号加载失败时引导到 `/accounts`；查看他人 owner 时所有写操作禁用。

## 已知限制/例外

- **持仓仍只读**：4 个数据列 + 详情图标；平仓只在品种详情 `OrderPanel`（F-10 异步任务语义不变）。
- **行详情只读但与写权限解耦**：挂单/保护单行最右「详情」在 owner 只读作用域仍可用；详情弹窗不提供撤单/改价/撤销。
- **筛选口径**：持仓的合约筛选仅作用于当前页；保护单类型筛选已改由后端 `kind` 服务端过滤，
  列表/total/统计同一集合；状态/时间等后端支持的筛选按全量生效。
- **保护单统计**：统计条与列表使用同一个服务端 `kind` 筛选，按作用域全量请求（最多 500 条），
  超出时提示“统计基于最近 500 条”，不用当前页冒充全量。
- **K 线抽屉成交上限 500 笔**：达到上限时提示“仅显示该合约最近 500 笔”，不伪装完整。
- **成交时间筛选时区**：起止仍按本地 **CST 自然日**（00:00:00.000–23:59:59.999）计算，
  请求序列化为带时区的 UTC ISO（`toISOString()`）；后端按 UTC 比较，因此 CST
  00:00–08:00 的成交不会被漏掉。前端不做 +8/时区换算。
- **保护单类型筛选（服务端全量）**：`GET /api/protective-orders` 支持 `kind`，类型筛选在 SQL
  层服务端过滤，列表/total/统计为同一集合，前端不再提示“类型筛选作用于当前页”。
- **OCO 组跨页腿**：列表支持按 `oco_group` 查询；点击 OCO 入口后按组读取完整腿（跨页也可），
  仅「恰好 2 条、均为 ARMED、止损/止盈各一、可编辑、无策略/旧 trailing」才打开组改价；任一条件
  不满足即 fail-closed 提示原因且不提交半组更新。
- **旧总览专属能力已移除**：成交动态列表、`OpenOrdersCard`、旧保护单独立页面与侧栏入口不再存在。
- **admin 多 owner `activeId`**：tradeAccounts 只认本人 owner 的 active；他人视图走 owner 只读作用域（P2-01）。
