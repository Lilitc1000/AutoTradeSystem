# 功能与领域行为契约

> 本目录回答：**修改某个功能/领域前，当前必须理解并保持什么行为**。
> 需求状态只查 `docs/features/requirements/current.md`；待办/阻塞只查 `docs/backlog.md`；验收证据与历史查 `git` 与 `backend/data/acceptance/`。

## 怎么用

1. 先看目标页面/领域的对应文档，读「功能描述、数据来源、页面联动、已知限制」。
2. 行为/边界/失败语义变化时，同一 commit 更新对应 feature 文档和测试。
3. 只改实现细节、不改行为时，不更新 feature 文档。
4. 如果发现文档在写“某次验收通过/已提交/某历史批次”，按 `docs/agents/workflow.md §7.4` 清理：提炼有效规则后删除历史。

## 页面 / 功能契约

| 文档 | 覆盖范围 |
|---|---|
| `accounts.md` | `/accounts` 交易账号、连接测试、切换预检、CTP 服务窗口、认证开关 |
| `backtest.md` | `/backtest` 回测任务/详情、区间、换月、扫描、报告 meta、慢执行、自动跟踪逐日名单 |
| `dashboard.md` | `/dashboard` 交易工作台五 Tab、K 线抽屉、保护单唯一入口 |
| `global-shell.md` | 全局外壳、导航、错误路由、响应式外壳 |
| `login.md` | `/login` 登录与会话 |
| `market.md` | `/market` 行情列表、门槛三组、批量行情、来源徽标 |
| `market-symbol.md` | `/market/:symbol` 行情详情、订单/K 线/分时/换月标记 |
| `password.md` | `/password` 修改密码 |
| `protective-orders.md` | 保护单管理、OCO、触发/来源/归零 sweep |
| `settlements.md` | `/settlements` 权益/结算记录、导入、自动拉取、详情/导出 |
| `setup.md` | `/setup` 首启初始化 |
| `strategies.md` | `/strategies` 策略/版本/实例、向导、运行检查、自动跟踪配置/监控 |
| `users.md` | `/users` 用户管理、配额、级联/审计 |
| `system-trading.md` | 跨页面交易链路：执行行情源、多账号在线、RollPlan、CostProfile、R-10、amend、outbox |
| `system-account-ops.md` | 无独立页面的账户/鉴权/运维系统行为 |
| `system-data-strategy.md` | 无独立页面的数据与策略系统行为 |
| `strategy-ir-and-runtime.md` | `STRATEGY_PLAN` / IR / CODE 的详细领域契约（schema/运行时/执行/API/失败路径）；§16 Rolling Universe（自动跟踪 policy/resolver/回测/实盘调度/SDK） |

`inventory.md`（旧功能基线台账）与 `ir-scan.md`（S10 过程/验收页）已清理删除；其中永久规则已由上述文档承接，历史查 git。不再创建“总台账”或过期的验收清单。

自动跟踪品种范围（Rolling Universe）没有独立页面：用户可见契约见 `strategies.md` 与 `backtest.md`，后台进程见 `system-data-strategy.md`，字段/状态/失败矩阵见 `strategy-ir-and-runtime.md §16`；剩余验收/部署见 `docs/backlog.md §5` Q-09。

## feature 文档模板

```text
# 功能名（/route 或领域名）

> 需求状态见 docs/features/requirements/current.md；待办/阻塞见 docs/backlog.md。
> 本文只描述当前行为契约；验收证据与历史查 git 与 backend/data/acceptance/。

## 功能描述
## 数据来源 / 权限与账号边界
## 页面/进程联动
## 状态与流程
## 失败语义与边界
## 已知限制 / 非目标
## 关联契约与实现入口
```

不要写：按日期进度流水、需求 DONE/PARTIAL、历史验收批次、commit hash、临时测试数量、容器 Up 时间、旧走查清单。
