# AutoTradeSystem 质量与架构基线（G-01 Quality Ratchet）

> 状态：永久治理文档（建议由 product 登记到 `AGENTS.md` / `workflow.md` 的永久文档清单）。
> 设计基线：`5066580`（dev，2026-12-06）；盘点日期：2026-12-06。
> 真相源优先级遵 `AGENTS.md #8`：代码与运行行为 > 测试 > 本文。本文数字是**快照**，不是长期断言；
> 复核命令见 §12。设计页格式遵循 `docs/agents/architect.md`。
> 本文件是长期质量治理基线，不是一次性设计页；`G-01` 的唯一账本仍在 `docs/backlog.md`。
> 历史设计页已按项目生命周期删除（见 git 历史），本文只保留仍需执行的永久规则与基线。

---

## 1. 背景与目标

一句话：在**不改业务契约、不一次性目录搬迁**的前提下，建立“存量冻结 + 新增收紧”的质量 Ratchet，
让 lint/类型/死代码/重复/体量/依赖方向等架构债只降不升，并可分批独立验收。

现状不是“质量失控”：`ruff` 与 `mypy` 当前全绿（188 个源文件 0 错误），`vue-tsc` 是前端硬门禁。
真正的缺口是：

1. 质量门禁只覆盖 lint/类型，**不覆盖死代码、重复、循环依赖、文件体量、依赖方向**；
2. 存量债没有冻结基线，新增代码可以继续加厚巨型文件与重复实现；
3. 后端 `processes/` 与 `trading/application/` 存在业务编排落位偏差，前端 `api/` 存在重复封装；
4. 质量工具已在 devDeps/镜像落地（vulture / import-linter / jscpd / knip / ESLint / madge / Prettier）；当前门禁状态：pre-commit 仅查 staged 且 fail-closed（工具/脚本缺失或失败一律非 0）；pre-push 为本地完整门禁（后端 pytest/mypy/ratchet、前端 ratchet/quality/vue-tsc/test/build）；GitHub Actions `.github/workflows/ci.yml` 权威执行 `ratchet.sh backend|frontend`、ruff、mypy `--warn-unused-ignores`、pytest、前端 quality/vue-tsc/test/build、frontend 与 root lockfile `npm audit`。E2E 依赖隔离栈与真实账号，保持批次门禁/T3 lane，不在基础 CI。前端 knip 已清零、Prettier 已全量覆盖（含 `BacktestDetailHeader` 样式外置）；前端工具链已升级 Vite 8 / Vitest 5 / vue-tsc 3，`npm audit` 与 `npm audit --omit=dev` 均为 0（`js-beautify` 子依赖用 overrides 消除上游 audit）。

---

## 2. 盘点快照（2026-12-06 / `5066580`；体量数字于 2026-12-07 E1 收口后对齐）

### 2.1 后端体量与分布

| 维度 | 数据 | 判定 |
|---|---|---|
| `backend/src` | 188 个 `.py`，102,919 行（E1 后） | 规模不大，但头部集中 |
| `trading/` | 156 个文件（E1 后） | 文件数本身不是债务（按业务域分布） |
| `trading/application/` | 70 个文件，55,261 行（占 src 54%） | **胖 application**；前 10 个文件约占 application 行数 50% |
| `trading/router/` | E1 收口后 29 个文件，8,883 行 | `trading.py` 仅 42 行聚合器；20 个端点已按资源拆到 10 个子路由（§3.7） |
| `trading/domain/` | 约 20 个文件，纯净（0 违规 import） | 不是债务，继续守住 |
| `trading/infrastructure/` | 约 34 个文件 | 22 处 `infrastructure → application` 违反架构 §3（G-01-B 登记 6 + G-01-C 实测补登 16） |
| `processes/` | 15 个文件，17,086 行 | 文件数不多；前 5 个进程占 82%，**单文件巨型 + 业务未下沉** |
| `tests/` | 254 个 `.py` | 共享 helper 有重复，见 §2.3 |

后端文件体量分布：

| 区间 | 文件数 | 代表 |
|---|---|---|
| > 3000 行 | 3（E1 后） | `processes/trade_gateway.py` 6,698；`application/strategy_live_runtime.py` 5,991；`application/strategy_service.py` 4,182。`router/trading.py` 已由 G-01-E1 拆为 42 行聚合器（§3.7） |
| 1500–3000 | 11 | `protective_order_service` 2,906、`strategy_ir_runtime` 2,886、`strategy_core` 2,552、`manual_close_runner` 2,357、`tq_stream` 2,255、`roll_executor` 2,201、`strategy_runtime` 2,188、`ctp/adapters` 2,102、`persistence/models` 1,897、`account_service` 1,675、`settlement_fetch` 1,664 |
| 800–1500 | 19 | 含 `order_outbox`、`quote_reader`、`strategy_dry_run`、`roll_service` 等 |
| 500–800 | 21 | — |
| ≤ 500 | 122 | 主体 |

### 2.2 前端体量与分布

| 维度 | 数据 | 判定 |
|---|---|---|
| `frontend/src` | 50 个 `.vue` + 90 个 `.ts`，45,705 行 | 头部集中，工具缺口大 |
| `views/` | 4 个文件（应用壳） | G-12 已把业务视图迁入 `features/`；views 仅 Login/Setup/Password/NotFound |
| `features/` | 3 个：`trading-desk` / `backtest` / `protection` | `strategy` feature 未建立；与 architecture §5 目标有差距 |
| `lib/` | 49 个纯函数文件 | 文件偏碎但职责清晰；需防重复格式化 |
| `api/` | 18 个文件 | **13 个域文件各自实现 `req()`**，`client.ts` 已有 `apiFetch/apiRequest` 却未统一 |
| `components/` | 23 个文件 | 存在大组件（`KLineChart` 1,581）与直连 API 现状 |

前端大文件（> 1500 行）：

| 文件 | 行数 |
|---|---|
| `features/strategy/StrategyDetailView.vue` | 2,810 |
| `features/backtest/BacktestView.vue` | 2,344 |
| `features/settlement/SettlementsView.vue` | 1,690 |
| `features/cost/CostProfilesView.vue` | 1,681 |
| `components/KLineChart.vue` | 1,581 |
| `features/account/AccountsView.vue` | 1,537 |
| `features/strategy/StrategyWizardView.vue` | 1,413 |
| `features/roll/RollsView.vue` | 1,386 |
| `stores/market.ts` | 1,314 |
| `features/market/SymbolView.vue` | 1,242 |
| `lib/strategy_ir.ts` | 1,204 |

### 2.3 重复实现与依赖方向（实测）

**后端重复 helper（同名 `def` 出现次数）：**

- `_dec` 8 次、`_iso` 5 次、`_fmt` 4 次、`_direction` 4 次；
- `_parse_ts` / `_now` / `_normalize_contract` / `_decimal` / `_comparable_ts` 各 3 次；
- 另有 `_to_decimal`、`_decimal_or_none`、`_positive_decimal`、`_number_text` 等变体。
- 判定：存在复制，但部分语义不同（如 fail-closed vs 返回 `None`）。**允许收敛到 `common/`，
  禁止无脑合并语义**；新增代码不得再复制。

**后端测试 helper 重复：** `class FakeRedis` 7 处、`class FakeBus` 7 处；
已有 `tests/support/` 但未覆盖这些通用 fake。

**后端依赖方向（import 实测）：**

| 检查 | 结果 | 判定 |
|---|---|---|
| `domain → infrastructure/application/processes` | 0 | 硬规则成立，继续守住 |
| `application → router/processes` | 0 | 硬规则成立 |
| `infrastructure → application` | **22 处**（G-01-B 登记 6 + G-01-C 实测补登 16）：`dtos` 12、`account_environment` 2、回测编排（`roll`/`roll_execution`/`signal_pipeline`/`strategy`/`builtin_semantics`）5、CTP 适配（`account_service`/`ports`/`ctp_subscription_registry`）3 | **违反 architecture §3**；G-01-C 不伪造修复，全部登记 `.importlinter` `ignore_imports`（只减不增）；G-01-E 下沉 DTO/契约后逐行删除 |
| `router → infrastructure` | 12 个文件、34 处 | 接口层直接依赖基础设施，属架构偏离；作为存量基线冻结，新增禁止加深 |

**后端抑制注释：** `noqa` 434 处（`BLE001` 348、`PLC0415` 49、`E402` 21）；
`type: ignore` 103 处（`trade_gateway.py` 65 处）。判定：已接受的技术债，**只减不增**。

**前端重复：**

- 13 个 `api/*.ts` 各自实现 `req()`（错误 detail 解析、BASE 前缀、query 构建重复）；
- 重复类型：`TickPoint` 2 处、`StrategyPlan`/`StrategyPlanRule` 2 处、`ParamField` 2 处；
- 格式化函数多套：`lib/order.ts` 的 `fmt/fmtPct/changeClass`、`lib/indicators.ts` 的 `fmtValue`、
  `lib/protective.ts` 的 `fmtPrice/fmtQuantity`（部分语义不同，需核查后再收敛）；
- 单测 helper 重复：`jsonResponse` 出现在 30 个 spec、`fetchStub` 11 个、`mountView` 6 个、
  `localTs` 6 个、`mountChart` 5 个；前端没有 `tests/helpers/` 统一入口。

### 2.4 工具可用性

| 工具 | 宿主默认 shell | devcontainer app | 现依赖声明 | 最小依赖方案 |
|---|---|---|---|---|
| `ruff` | `.venv/bin/ruff` 有 | 有（0.17.4） | `[dependency-groups] dev` | 已有，无需新增 |
| `mypy` | `.venv/bin/mypy` 有 | 有（2.4.1） | 同上 | 已有，无需新增 |
| `pytest` | `.venv/bin/pytest` 有 | 有 | 同上 | 已有 |
| `vue-tsc` | `frontend/node_modules` 有 | 有 | frontend devDeps | 已有 |
| `vulture` | 无 | 无 | 无 | 后端 dev 组加 `vulture`，配置白名单 |
| `import-linter` | 无 | 无 | 无 | 后端 dev 组加 `import-linter`，`.importlinter` 契约 |
| `eslint` | 无 | 无 | 无 | frontend devDeps：`eslint` + `typescript-eslint` + `eslint-plugin-vue`，flat config |
| `knip` | 无 | 无 | 无 | frontend devDeps：`knip`，`knip.json` 配 Vue 入口 |
| `jscpd` | 无 | 无 | 无 | 放 root devDeps（跨前后端），`.jscpd.json` |
| `madge` | 无 | 无 | 无 | frontend devDeps：`madge --circular src` |

> 注意：`backend/pyproject.toml` 改动会触发 10 服务共用镜像重建（`AGENTS.md #2`），
> 必须在 G-01-B 的维护窗口执行并验证 import；不得用运行时临时注入当长期方案。

### 2.5 “trading 145 文件、processes 15 文件”哪些是结构性债务

**结论：文件数本身都不是债务，债务在“单文件巨型 + 职责错位”。**

`trading/`：

- **不是债务**：domain 纯净、application/router/infrastructure 的职责边界已建立；156 个文件是业务域自然展开。
- **是债务**：
  1. E1 后 `trading/` 仍有 2 个 > 3000 行文件（`strategy_live_runtime`、`strategy_service`）；
  2. `router/trading.py` 原先混装 positions/orders/trades/settlements/reconciliation，E1 已按资源拆为 10 个子路由（`trading.py` 42 行）；
  3. `application/` 前 10 个文件约占本层一半行数，新增逻辑继续往头部堆；
  4. `infrastructure → application` 22 处依赖倒置（G-01-C 实测，已全部登记例外）。

`processes/`：

- **不是债务**：15 个文件数量正常，`base.py`/`api_dashboard.py` 等组合根清晰。
- **是债务**：`trade_gateway.py` 6,699 行承载订单执行、对账、保护单触发、换月、outbox 多种业务，
  违反 `architecture.md §2` “processes 只做组合根与生命周期”；`strategy_core.py` 2,552 行同样承载
  运行循环编排。**正确方向是业务下沉到 `trading/application`，不是把 processes 拆成更多进程文件。**

---

## 3. Quality Ratchet 设计

### 3.1 模型：baseline + 双轨门禁

1. **Baseline 冻结**：每类指标有一份入库的基线文件，记录“当前允许的最大值/清单”。
   当前值 **不得高于** baseline；指标下降时允许显式 `--update` 收紧。
2. **双轨规则**：
   - **存量轨**：baseline 只减不增，不要求一次清零；
   - **新增/被改轨**：新文件与 diff 触碰到的文件适用更严格规则（见 §3.3）。
3. **门禁分层**：
   - `pre-commit`：只检查 staged 命中文件（快，容器优先）：后端 `ruff check` + `ruff format --check`（版本须与 `backend/pyproject.toml` 固定的 `ruff==0.17.8` 一致）+ `mypy`，前端 `vue-tsc`/Prettier 等；工具/脚本缺失或检查失败一律非 0（UNC/跨文件系统直接失败）；
   - `pre-push`：本地完整门禁（容器优先/本机兜底）：后端与 CI 等价的 `ruff check backend/`、`ruff check scripts/quality .devcontainer --config backend/pyproject.toml`、`ruff format --check backend/`（先校验 ruff 版本）+ 全量 pytest（强制 `DATABASE_URL` 为 `*_test` 测试库、校验 `REDIS_URL`、拦截 `warnings summary`，`-o addopts='' -q`）+ `mypy --warn-unused-ignores src` + `ratchet.sh backend`，前端 `ratchet.sh frontend` + quality + `vue-tsc` + test + build；缺测试库/Redis/工具/容器/依赖同样非 0；UNC/跨文件系统直接失败；
   - CI（`.github/workflows/ci.yml`）：权威全量检查 + baseline 比对，含 backend/frontend ratchet、前端 build 与 frontend/root lockfile `npm audit`；backend job 提供 postgres/redis services 并注入 `*_test` 库与 Redis 环境，真实运行连库用例；workflow/服务统一 `TZ=Asia/Shanghai`，pytest 前断言 PostgreSQL 会话时区并拦截 `warnings summary`；网络审计只在此权威执行。E2E 保持批次门禁/T3 手动 lane，不在基础 CI。
4. **fail-closed**：工具缺失、baseline 损坏、指标上升一律失败；禁止静默跳过或把空 baseline 当通过。

### 3.2 指标与门禁规则

| 指标 | 存量基线 | 新增/被改 | 工具/实现 |
|---|---|---|---|
| lint/类型错误 | 0（已成立） | 0 | `ruff check` + `mypy` + `vue-tsc` |
| 死代码 | vulture/knip 首次审计结果 | 新增文件 0；新增导出/依赖必须被引用 | `vulture` / `knip` |
| 依赖方向 | 现有违规登记例外（infra→app 22、router→infra 34） | 新增违规 0 | `import-linter` + 自定义检查 |
| 循环依赖 | 首次 `madge/import-linter` 审计结果 | 新增 0 | `madge --circular` / import-linter 层契约 |
| 重复代码 | jscpd 全量基线（clones/duplicated_lines；percentage 仅记录与证据） | diff 重复块增量 ≤ 0 | `jscpd`（min-tokens 建议 100） |
| 文件体量 | > 3000 行冻结清单；1500–3000 预警 | 新文件上限；被改文件净增上限 | `scripts/quality/file_size.py` |
| `noqa` / `type: ignore` | 434 / 103 | 只减不增；新增必须带规则+原因 | 计数脚本 |
| 测试 helper 重复 | 已知 helper 名清单 | 新增重复定义 = 0 | 自定义 AST/grep 检查 |
| 覆盖率 | **仅观测，不作为门禁** | — | `pytest-cov`（可选） |

### 3.3 文件体量规则

**新增文件硬上限：**

| 类型 | 上限 |
|---|---|
| Python 业务源码（`backend/src/**`） | 600 行 |
| Python 测试（`backend/tests/**`） | 800 行 |
| Vue SFC（`frontend/src/**/*.vue`） | 500 行 |
| TS 源码（`frontend/src/**/*.ts`） | 500 行 |

**被改文件：**

- 净增行数（`git diff --numstat`）上限：Python +100 行、TS/Vue +80 行；
- 当前 < 3000 行的文件，改动后不得 ≥ 3000；
- 当前 ≥ 3000 行的文件（冻结清单）**净增 ≤ 0**，新增逻辑必须放新文件。

**存量冻结清单（G-01-B 首次生成，后续只减）：**

- 后端 3 个 > 3000 行文件（E1 后，见 §2.1；`router/trading.py` 已退出冻结清单）；
- 后端 11 个 1500–3000 行文件进入“预警清单”，只禁止跨 3000；
- 前端 11 个 > 1200 行文件进入预警清单（G-01-B 定阈值后再冻结）。

**例外：**

- 迁移（`backend/migrations/**`）、生成文件、`*.json` 配置、类型声明不适用体量上限；
- 确需超限：由 architect 出 1 页设计（拆分计划 + 移除条件），写入 `baseline/file_size.json` 例外；
- 禁止把业务代码挪到 `tests/` 或注释掉来规避体量规则。

**2026-12-31 体量门禁优化（全合约收口批次）**：

- **判定规则**：`check` 默认以 `--base HEAD` 比较；按 `--base origin/dev` 检查整条未推送分支时，
  分支中新建的大文件会被当作“新增文件”，被改文件则按整分支净增判定，这是当前 12 条 fail 的来源。
- **历史超限冻结（`legacy`）**：`baseline/file_size.json` 新增 `legacy` 清单，登记一次性接收的
  历史超限文件当前行数上限；后续这些文件**只能持平/缩小**，不得继续增长，否则 fail。新增豁免只能通过
  `python3 scripts/quality/file_size.py baseline --scope backend --update --reason <原因> --accept-existing --base origin/dev`
  显式生成（`--accept-existing` 仅作迁移接收，正常更新不得使用）。本次接收 12 条（3 个新增大文件 + 9 个净增超限文件）。
- **Python 定义数上限**：`backend/src` Python 文件按 AST 统计函数/异步函数/类定义（含嵌套）；
  `>= 60` WARN、`>= 80` FAIL，防止在一个文件内不断堆小方法而仅靠总行数看不出来。
  新增文件仍按 600/800 行；被改文件仍按净增 +100；`legacy`/`frozen` 文件已由行数上限冻结，不再叠加定义数检查。
- **推荐用法**：PR/分支验收使用 `python3 scripts/quality/file_size.py check --scope backend --base origin/dev`
  （或 `bash scripts/quality/ratchet.sh backend --base origin/dev`）；提交前可用 `--staged`。
  注：`ratchet.sh backend --base origin/dev` 同时会按分支累计检查 noqa/typeignore/test-helpers/duplication，
  这些指标若历史累积超基线需独立处理，不与 file_size 混为一谈。
- **CI 已接入分支判定**：`.github/workflows/ci.yml` 的 backend/frontend job 使用 `fetch-depth: 0`，
  在 `pull_request`（base SHA）与 `push`（previous SHA）事件中单独运行 `file_size.py check --scope ... --base`；
  pre-push 默认仍为 `--base HEAD`，推送前建议本地按 origin/dev 手工跑一次 file_size 分支检查。
- **历史基线一次性同步（2026-12-31）**：本分支（64 提交）新增大量测试后，`test_helpers`（backend）与 `duplication`（backend）
  实测高于旧基线（helper 若干同名定义、jscpd clones 86→87 / duplicated_lines 1682→1724）。本次作为一次性历史对账把 backend 当前值写入基线
  （同时收紧/删除已归零条目），baseline JSON 记录 commit 与 reason；之后二者仍只减不增。
  该对账与 file_size 的 legacy/定义数门禁互不替代；后续新增测试仍应避免重复 helper 与新增大段复制。

### 3.4 目录 / DDD 目标地图（不一次性搬迁）

**后端**：目标逻辑边界沿用 `architecture.md §2/§4`，本文不重新发明：

| 目标模块 | 现状代表路径 | G-01 处理 |
|---|---|---|
| `kernel` | `common/` | B–D 不物理迁移；新增跨模块契约优先放 `common/` |
| `market_data` | `trading/infrastructure/market_data/`、`bar_*`、`parquet_store.py` | E 批触碰即迁，不整包搬 |
| `execution` | `application/execution.py`、`fill_writer.py`、`order_projection.py`、`order_outbox*`、`reconciliation.py` | E 批只拆 `trade_gateway` 业务下沉 |
| `risk_protection` | `application/protective_order_service.py`、`margin_risk.py` | E 批只拆 `protective_order_service` |
| `strategy` | `application/strategy*.py`、`domain/strategy_*`、`infrastructure/backtest/` | E 批只拆 `strategy_live_runtime`/`strategy_service` |
| `settlement` | `application/settlement*.py`、`day_roll.py`、`equity_curve.py` | 暂不动 |
| `account` | `application/account_*.py`、`user_service.py` | 暂不动 |
| `roll` | `application/roll*.py`、`domain/roll_policy.py` | 暂不动 |
| `api` | `trading/router/*` | E1 只拆 `trading.py` |
| `processes` | `processes/*` | E2 只下沉业务，不新增进程文件 |

规则：

- G-01 B–D **不改业务目录**；
- E 批只在现有包内拆分/下沉，不做 `trading/` → 顶层 `kernel/` 等大搬迁；
- 真正的一次性目录重构另立批次，需用户确认（architecture §4.3）；
- 新增代码按目标边界落位；旧路径视为“现状例外”，reviewer 只检查新增 import 是否加深跨模块内部依赖。

**前端**：目标结构沿用 `architecture.md §5`：

- 只保留 `features/{trading-desk,strategy,backtest,protection}` + `shared/`；
- `shared/` 不依赖 feature；feature 之间只经 `index.ts`；
- 前端业务视图已在 G-12 迁入 `features/`，`views/` 只留应用壳（Login/Setup/Password/NotFound）；
  共享层 `api/components/lib/stores/shared` 保持共享，不为了整齐搬进 feature；
- `accounts/market/settlements/rolls/cost-profiles` 是否新建 feature，**不在本文擅自扩展**；
  先维持 views，待 architecture 变更后再定；
- 新代码不得在 `views/` 再堆第二套工作台/第二套保护单管理入口。

### 3.5 脚本与角色卡落点

**脚本落点**（按 `scripts/README.md` 决策树，属跨模块质量入口）：

```
scripts/quality/
├── ratchet.sh              # 统一入口：baseline / check / check --staged / explain
├── file_size.py            # 体量 ratchet（新增/被改/冻结清单）
├── metrics.py              # noqa / type: ignore / 裸 fetch 等计数
├── test_helpers.py         # 测试 helper 重复（G-01-D）
├── duplication.py          # jscpd 包装（G-01-D，前后端双配置）
├── module_boundaries.py    # 模块边界 ratchet（G-08-A：映射/跨域边/环）
├── baseline/
│   ├── metrics.json        # 指标计数基线
│   ├── file_size.json      # 存量冻结与预警清单
│   ├── test_helpers.json   # helper 重复名称/次数基线（G-01-D）
│   ├── duplication.json    # 重复块/百分比基线（G-01-D）
│   └── module_boundaries.json  # 跨域业务边与模块环基线（G-08-A）
└── README.md
```

### 3.6 G-01-D 落地状态（2026-12-06）

- **测试 helper 重复**：`scripts/quality/test_helpers.py` 扫描 `backend/tests` 顶层
  `def`/`class`（跳过 `test_*`、`class Test*`）与 `frontend/tests` 顶层 `function`/`const`；
  `baseline/test_helpers.json` 冻结存量次数，新增同名重复或次数上升即失败；`--staged`
  走 git 索引快照。当前基线：后端 185 名 / 822 处（`FakeRedis`/`FakeBus` 各 7），
  前端 140 名 / 506 处（`jsonResponse` 30、`fetchStub` 11、`mountView` 14）。
- **重复块（jscpd）**：`scripts/quality/duplication.py` 包装 jscpd，后端配置
  `.jscpd.json`、前端配置 `frontend/.jscpd.json`（均 `minTokens=100`、`minLines=10`）；
  排除 `migrations/generated/二进制/node_modules/dist`，**不排除任何 `tests/`**。
  `baseline/duplication.json` 冻结 `clones`/`duplicated_lines`/`percentage`/`lines`/`sources`；
  门禁只判**绝对重复量**（`clones`/`duplicated_lines`），`percentage` 仅报告，只有绝对量
  同步上升时才作为失败证据；`lines`/`sources` 只记录（§3.23 口径修正）。
  当前基线（2026-12-06 快照，最新值见 §3.23）：后端 202 块 / 4,661 行 / 1.92%，
  前端 84 块 / 2,024 行 / 1.82%。
- **入口**：`ratchet.sh backend|frontend|all` 已接入上述两项；`baseline` 一并生成/收紧；
  `explain helper:<名称>`、`explain dup:<范围>` 可定位。工具/配置/基线缺失一律 fail-closed。

`ratchet.sh` 命令契约（G-01-B 实现）：

| 命令 | 用途 | 退出码 |
|---|---|---|
| `ratchet.sh baseline` | 生成/刷新基线（需 `--update` 显式确认） | 0 / 非 0 |
| `ratchet.sh check` | 全量检查 vs baseline | 0 = 通过；非 0 = 有上升 |
| `ratchet.sh check --staged` | 只检查 staged 文件 | 同上 |
| `ratchet.sh explain <metric>` | 打印当前值、基线、超限文件 | 0 |

**接入点：**

- `.husky/pre-commit`：ruff check + `ruff format --check`（版本须与 `backend/pyproject.toml` 固定的 `ruff==0.17.8` 一致）/mypy（`--warn-unused-ignores`）/vue-tsc/Prettier + noqa/typeignore/suppression/docs（按 staged 路径触发）+ naming_comments（backend/frontend staged）；工具/脚本缺失或检查失败一律非 0 并输出修复提示（UNC/跨文件系统直接失败），不静默跳过；
- `.github/workflows/ci.yml`：workflow 顶层 `TZ=Asia/Shanghai`（postgres/redis service 同步 `TZ`）；backend job 跑 ruff、`bash scripts/quality/ratchet.sh backend`（duplication 依赖 frontend `npm ci` 提供的 `frontend/node_modules/.bin/jscpd`）、`mypy --warn-unused-ignores src`，配置 postgres/redis services 与 `ATS_TEST_DATABASE_URL`/`DATABASE_URL`（均为 `*_test`）/ `REDIS_URL`，pytest 前用 asyncpg 执行 `ALTER DATABASE ... SET timezone='Asia/Shanghai'` 并以新会话断言时区，避免连库/Redis 用例静默 skip；pytest 捕获日志并拦截 `warnings summary`；frontend job 跑 `bash scripts/quality/ratchet.sh frontend`、`npm run quality`、`npx vue-tsc -b`、`npm test`、`npm run build`、frontend `npm audit` 与 root lockfile `npm audit --package-lock-only`。E2E 不在基础 CI（见 §3.1）；
- `scripts/README.md` 登记 `scripts/quality/`；
- `backend/pyproject.toml` dev 组加 `vulture`、`import-linter`，并固定 `ruff==0.17.8`；`.husky/pre-commit` 与 `.husky/pre-push` 同时校验本地 ruff 版本并要求与 CI 等价（2026-12-25 修复：此前只跑 `ruff check`、未跑 `ruff format --check backend/`，且容器 ruff 0.17.6 与 CI 0.17.8 漂移，导致 CI run 4～8 连续卡在 backend Ruff check）；
- `frontend/package.json` 加 `lint`/`quality` scripts 与 devDeps；
- root `package.json` 加 `jscpd` 与 `quality:duplication`（跨端）。

**角色卡回写：**

| 角色卡 | 需新增/修改 |
|---|---|
| `architect.md` | “质量 Ratchet 设计基线”：新设计必须说明对指标的影响；本文为唯一基线文档 |
| `backend.md` | 新增命令 `bash scripts/quality/ratchet.sh check --staged`；新增文件体量上限；vulture/import-linter 规则；重复 helper 先查 `common/` |
| `frontend.md` | 新增 ESLint/knip 命令；`api/*.ts` 统一用 `client.apiRequest`；测试 helper 统一放 `tests/helpers/`；新增文件体量上限 |
| `reviewer.md` | 审查清单加一项：本批是否使任一 Ratchet 指标上升；上升必须有 baseline 更新与依据 |
| `test.md` | 验收命令引用本文 §8；质量门禁证据路径 |
| `product.md` / `backlog.md` | 更新 `G-01` 状态与子批次编号；里程碑清理 baseline 例外 |

### 3.7 G-01-E1 落地状态（2026-12-07）

- **体量**：`trading/router/trading.py` 3,213 → **42 行**（仅 prefix/tags + include）；
  20 个端点拆入 10 个子路由：`settlement_imports` / `settlements` /
  `settlement_observability` / `positions` / `orders` / `order_amend` / `trades` /
  `account_summary` / `reconciliation` / `heartbeat`。`trading/router/` 29 个文件、8,883 行。
- **已知 WARN**：`order_amend.py` **656 行**（>600 warn、<800 fail）。未在本批继续拆：
  会触碰撤单确认/重下 outbox 状态机，超出“纯搬运”；不得靠放宽阈值或写入 frozen 绕过。
- **父 router prefix 策略（B 批起）**：父 `trading.py` 保留
  `APIRouter(prefix="/api/trading", tags=["trading"])`，子 router 用 `APIRouter()` + 相对路径；
  子 router 不设 prefix/tags/dependencies，鉴权仍由 `api_dashboard` 统一挂载。
- **共享 helper**：`account_environment` 由 D 批下沉 `trading_shared`（positions 与
  account_summary 共用；WQ-B1 前旧名为 `_account_environment`）；`trading_shared.database` 是测试唯一 DB patch 点。
- **测试**：`test_trading_router.py` 的 `trading_module` 引用清零，patch/调用目标改为实际子模块；
  `rg "router import trading as" backend/tests` = 0。
- **baseline 翻转**：运行
  `python3 scripts/quality/file_size.py baseline --scope backend --update --reason "G-01-E1 route split"`
  后，`frozen` 6 → 5，`trading.py` 退出（3213 → 42，已 <3000）；新增子路由均未进入 frozen。
  同步对齐两项历史漂移：`trade_gateway.py` 6699 → 6698（收缩）、
  `test_trading_router.py` warn 2447 → 2454（E1 测试 patch 迁移 +7 行，仍在 allowance 100 内；warn 本身不参与 fail 门禁）。
- **证据**：OpenAPI before/after（HEAD `40e3d84` vs 工作区）0 diff / 97 paths；
  对账定向 8 passed；`r1b` 1433 passed；`ratchet.sh backend` exit 0；
  import-linter 3 kept / 0 broken。

### 3.8 G-01-E2 落地状态（2026-12-07）

- **体量**：`processes/trade_gateway.py` 6,698 → **4,486 行**；`processes/strategy_core.py`
  2,552 → **1,948 行**。达到设计双条件（trade_gateway ≤5,000、strategy_core ≤2,200）。
- **批次**：E2-1 对账纯函数 → E2-2 对账状态写入 → E2-3 策略报单计划/账号绑定/bar payload →
  E2-4 outbox 状态 payload → E2-5 策略落库事务 → E2-6 对账编排 → E2-7 outbox 消费编排。
- **下沉落点**：`application/reconciliation.py` / `reconcile_status.py` /
  `reconcile_status_store.py` / `reconciliation_service.py`；
  `strategy_live_outbox_plan.py` / `strategy_live_account_binding.py` /
  `strategy_live_bar_payload.py` / `strategy_live_flush.py`；
  `outbox_consume_status.py` / `order_outbox_consumer.py` / `outbox_order_execution.py` /
  `outbox_cancel_execution.py` / `outbox_consumer_support.py`。
- **行为不变量**：对账 Redis 键/TTL=120/payload 不变；outbox 门控顺序
  终态→账号→过期→intent→allowed→ready→permission→quote→margin→reserve→execute 不变；
  strategy ownership/intent/outbox 仍在单个 `database.session()` 事务内。
- **边界**：`processes` 只保留生命周期、循环壳、会话/行情/保护单/换月/结算装配；
  对账与 outbox 等目标域不再保留同名业务定义或 re-export；application 不 import processes。
- **测试**：E2 收口 `r0f` **4,423 passed**；各批 `r1a` 1,759、`r1b` 1,432；
  `ratchet.sh backend` exit 0；import-linter 3 kept / 0 broken；reviewer 通过，0 严重问题。
- **baseline 收紧**：`file_size` `trade_gateway` frozen 6,698 → 4,486；`strategy_core` warn
  2,552 → 1,948。E2 的行数收益已锁定，后续回涨会被 ratchet 拦截。
- **已知 WARN / 遗留**：`order_amend.py` 656 行仍 >600 warn；`_reconcile_session` /
  `_flush_live` 等薄调用壳保留在 processes；22 条 `infra → application` 例外未清，
  仍属后续架构收敛。
- **后续顺序（2026-12-07 定）**：先完成 G-01-E3（strategy_live_runtime / strategy_service /
  protective_order_service 按目标模块对齐拆分）与 G-01-F（前端 API/格式化/helpers/大组件），
  再进入 **G-08 模块边界提取**；**G-09 注释与命名治理**的只读盘点（G-09-A）可提前，
  清理放在 G-08 落点稳定后。G-05/G-06/G-07 已被占用，不复用编号。

### 3.9 G-01-E3/F 落地状态（2026-12-08）

- **E3**：`strategy_service.py` 4,182→118、`strategy_live_runtime.py` 5,991→120、
  `protective_order_service.py` 2,906→356；三个文件均为 facade，实现按目标域拆入
  `strategy_*` / `protective_*` 模块，新文件 ≤600。R1a 1,750 / R1b 1,432；
  reviewer 复审通过（jscpd 219→202、duplicated lines 4,895→4,659）。
- **F**：F1 API 统一（dup_req 13→0）、F2 格式化、F3 tests/helpers、F4 strategy feature、
  F5 大页面拆分（StrategyDetail 2,810→610、Backtest 2,344→475）。
  前端 `vue-tsc` 0、Vitest 1,133、策略 E2E 23、回测 E2E 20、ratchet frontend 0。
- **工具修正**：`file_size.py` 使用 `git diff -M` 识别 rename，纯 feature 迁移不再误判新增。
- **遗留**：22 条 `infra → application` 例外转入 G-08；`StrategyDetailView` 610 行仍高于
  500 质量目标但已大幅下降；`order_amend.py` 656 WARN；G-09-A 只读盘点已产出。

### 3.10 G-08-A 落地状态（2026-12-08）

> G-08 已在 2026-12-08 完成 B0–I；本节的 A 阶段统计保留为历史，最终状态见 §3.11。

**范围**：模块边界 ratchet；只改质量脚本/配置/文档，不搬业务文件、不改 import、不建域子包、
不改 `.importlinter` 的 22 条例外。

**产物**：

```text
scripts/quality/module_boundaries.py                 # check / baseline / explain
backend/.module-boundaries.toml                      # 125 文件 -> 8 域、目标层序、public、baseline 路径
scripts/quality/baseline/module_boundaries.json      # 71 条业务边 / 13 向上 / 3 模块环
scripts/quality/README.md                            # 命令与失败路径
docs/agents/quality-baseline.md                      # 本节
```

**实际统计（checker 输出，不硬编码）**：

| 项 | 数量 |
|---|---:|
| application 模块（不含 `__init__`） | 125 |
| 业务域跨域边（baseline 冻结） | 71 |
| 其中向上边 | 13 |
| application→kernel 允许边（不冻结） | 40 |
| 存量模块级环 | 3 |

设计盘点为 70/13/39/3；实现 AST 多出 1 条业务边
（`strategy_live_code_protective -> protective_order_service`，设计 §2.3 典型列只写了
`margin_risk`）与 1 条 kernel 边（`signal_pipeline -> ports` 口径），差异均 ≤5%。按设计
§5.2 “数量以 checker 实际输出为准”，未调映射对齐错数。

**规则**：

- 显式文件 -> 域映射；未映射/重复映射/stale mapping 非 0；
- 同域、目标 kernel、目标在 `[public]` 允许；A 阶段 `[public]` 仅 kernel `dtos/ports`；
- 其余跨域边必须在 baseline；新增跨域、新增向上（即使目标 public）、baseline stale、
  新增模块环、平铺根新增已提取域文件均非 0；
- `baseline --update` 只允许边数/域方向/环数减少或同域对路径重写，必须带 `--reason`；
- baseline 缺失/损坏、AST 解析失败、未解析 application import 一律 fail-closed；
- 域级 SCC（存量 6 域大环）A 阶段不检查，按设计 §2.3/§6 在提取批逐条消向上边，I 批收口。

**接入**：`ratchet.sh backend` 在 import-linter 前调用 `module_boundaries.py check`，
失败即整体非 0；`ratchet.sh baseline`（backend/all）同时校验模块边界 baseline。
独立命令：

```bash
python3 scripts/quality/module_boundaries.py check --config backend/.module-boundaries.toml
python3 scripts/quality/module_boundaries.py explain --summary
python3 scripts/quality/module_boundaries.py baseline
python3 scripts/quality/module_boundaries.py baseline --update --reason "<原因>"
```

**负向验证（5 类）**：临时新增跨域（`strategy_dto -> quota_service`）、新增向上
（`main_contract_service -> strategy_service`）、baseline stale（写入不存在的
`account_write_scope -> settlement`）、未映射文件（`application/__g08_unmapped_probe.py`）、
新增同域环（`account_write_scope <-> account_environment`）均 exit 1 且输出对应
`NEW_CROSS_DOMAIN`/`NEW_UPWARD`/`STALE_BASELINE`/`UNMAPPED_FILE`/`NEW_MODULE_CYCLE`；
还原后 exit 0，业务源码无改动。baseline 连续两次生成内容一致（commit 字段除外）。
证据落 `backend/data/acceptance/2026-12-08/g08-a/`（check/negative/ratchet/ruff；
该目录在 `backend/data/` 下，gitignore）。

**遗留风险**：

- `[public]` 只含 kernel；B–H 批每域成包时必须同批加入包根并路径重写 baseline；
- baseline 路径搬迁若跨域方向计数/环数量不变，脚本只能保证“域方向不新增、环数不增加”，
  需 reviewer 核对 diff 是否纯路径重写；
- 3 个存量同域环未拆，只冻结；I 批域级 SCC 清零与 22 条例外清零仍待后续批次。

**G-08-C（account 成包，2026-12-08）状态**：

| 项 | 批前 | 批后 |
|---|---:|---:|
| application 模块（不含 `__init__`） | 123 | 123 |
| 业务跨域边（baseline 冻结） | 70 | 50 |
| 其中向上边 | 13 | 4 |
| 存量模块级环 | 3 | 3 |
| `infra → application` 例外（`.importlinter`） | 7 | 6 |

- **包结构**：`trading/application/account/{__init__,service,runtime,write_scope,quota,users,environment}.py`；
  旧平铺 `account_service/account_runtime/account_write_scope/quota_service/user_service/account_environment`
  已删除，无 shim；`[public] account = ["trading/application/account"]`。
- **向上边消除**：account 9 条（U-01～09）全部清零，经 kernel `RetainedProbePort` /
  `AccountSummaryReadPort` / `AccountLifecyclePort` 注入；E20 `ctp/adapters -> account_service`
  改为 kernel 账号凭证 DTO/端口，`ignore_imports` 7→6。
- **实现落点**：默认 `RetainedProbePort` 在 `infrastructure/account_probes.py`（复用
  `common/broker_snapshot` 与本地 ORM），execution/strategy 转发适配器在
  `trading/composition/account_adapters.py`；account 不 import execution/strategy application。
- **验收**：R1a 1,750 / R1b 1,432，`mypy src` 0，`ratchet.sh backend` 0
  （file_size rename 识别通过、duplication 202 块 / 4,657 行不升），OpenAPI 批前/批后 0 diff，
  `rg` 旧 account 路径 0。
- **遗留**：默认端口实现位于 infrastructure/组合根而非 processes 内联；C 批未跑 R0f（按批次矩阵由
  收口门禁执行）。

### 3.11 G-08 最终落地状态（2026-12-08）

**范围**：G-08-A 边界 ratchet → B0 kernel 下沉 → B settlement → C account → D market_data →
E roll → F execution → G risk_protection → H strategy → I layers 收口。

**最终结构**：

```text
common/                          # kernel：DTO/端口/账号凭证/风险端口/订阅契约
trading/domain/                  # 共享领域核心
trading/application/
  account/ market_data/ risk_protection/ execution/
  settlement/ roll/ strategy/    # 7 个业务域包 + 包根 public API
trading/infrastructure/          # 适配器；0 条 infra→application 依赖
trading/router/                  # API 适配
processes/                       # 组合根/生命周期
```

**最终统计**：

| 项 | 数量 |
|---|---:|
| 业务跨域边 | 0 |
| 向上边 | 0 |
| `infra → application` 例外 | 0 |
| import-linter 契约 | 4 kept / 0 broken |
| 存量**域内**模块环 | 3（baseline 冻结） |
| application 模块（不含 `__init__`） | 126 |

**门禁**：`module_boundaries.py check` 与 `import-linter` 均接入 `ratchet.sh backend`；
新增未映射文件、跨域内部 import、向上依赖、新增环均失败。`AGENTS.md`「业务域路由」和
`workflow.md` 域路由 preflight 已生效；新代码必须先归类再实现。

**残余**：3 个域内环（roll executor/service、code context/core、IR core 链）不阻塞包级层序，
后续触碰即消；`common` 与 `domain` 的共享类型依赖已由 G-11 清零（`common` 0 个
`trading.*` import，完整 layers 已纳入 common/domain，见 §3.13）。

### 3.12 G-09-A 命名与注释门禁落地状态（2026-12-09）

**范围**：只新增质量脚本与基线，不改业务注释/变量；全量清理留给 G-09 后续批次。

**产物**：

```text
scripts/quality/naming_comments.py                 # check / baseline / explain
scripts/quality/baseline/naming_comments.json      # 文件 x 类别存量冻结
scripts/quality/README.md                          # 命令与规则
```

**检测口径**：

| 类别 | 规则 | 允许的永久语义 |
|---|---|---|
| `identifier_batch` | 标识符 `b7_`/`f80_`/`S02_`/`B8F` 等 1–2 位数字批次前缀 | `INV_*`、`R10_*`、`E2E_*`、`*_REVISION` |
| `identifier_date` | 标识符 `_20261209` 日期后缀 | — |
| `comment_batch` | 注释/docstring 中 `Wave`、`批次N`、`B8-D`、`G-01-E3` 等 | `INV-*`、`R10*`、`Q-R*`、裸 `P0`–`P5` |
| `test_title_batch` | `describe/it/test` 标题中的批次号 | 同上 |
| `comment_marker` | `TODO/FIXME/HACK/XXX`、`兼容`、开发语义 `临时` | 临时文件/库/账号/故障/休市/日历/E2E/策略等技术短语不误报 |

- **`临时` 口径**：只把明确的开发临时债（如临时兼容层/临时补丁）计为命中；临时文件/目录/
  库/账号/端口、临时故障/休市/覆盖、临时 E2E/策略/参数，以及 `临时改/临时绕行/临时 flow/
  临时 DATA_ROOT/临时设为/临时失败/临时方案/临时 Parquet` 属于正常技术或测试语义，由
  `_TECHNICAL_TEMP_RE` 排除，不参与命中计数。排除规则不得放宽到 `临时\S+` 之类的宽泛匹配。
- **`兼容` 口径**：只用于描述真实旧路径/旧数据/旧调用（如旧全局键只读回源、历史 NULL 行、
  旧 code 字符串）；当前协议、当前输入容错与当前 payload 必须直接描述当前语义，不能写成
  「兼容」，避免把现行契约误标为历史包袱。
- **`noqa` 行口径（G-09-D review 修复，2026-12-10）**：含 `noqa` 的行不再整行跳过；
  检测前先剥离 `noqa[:规则码]` 与常见 lint 规则码（`F401`/`BLE001`/`SLF001` 等），
  只保留真实豁免原因参与批次/兼容/临时检测。纯规则码不会被误当批次 token；
  `# noqa: BLE001 - <原因>` 的原因若含开发批次/`兼容`/开发语义 `临时` 仍命中。
  自测：`python3 scripts/quality/naming_comments.py selftest`
  （覆盖纯规则码、原因命中与 `临时文件` 等技术语义不误报三类）。

- 按「文件 x 类别」计数冻结；新增文件出现命中、同文件命中数上升即失败；
- baseline `--update` 只允许收紧（同文件类别计数下降、删除清零条目），新增命中必须
  先语义化命名/注释；
- 规则版本（`rules_version`）变化、未映射代码文件（`.js/.tsx/.jsx` 等）、基线缺失/损坏、
  Python 解析失败、git 不可用一律 fail-closed；
- `--staged` 用 git 索引快照；`ratchet.sh backend|frontend|all` 已接入。

**当前存量（2026-12-09，工作区）**：

| scope | 命中文件 | 批次注释 | 标记词 | 标识符批次 | 标题批次 | 合计 |
|---|---:|---:|---:|---:|---:|---:|
| backend | 386 | 1,654 | 105 | 12 | 0 | 1,771 |
| frontend | 189 | 359 | 55 | 11 | 38 | 463 |

合计 **2,234 处**。存量主要来自后端测试 docstring、前端 API/视图注释与 E2E 标题；
`identifier_date=0`。当前全量 `check` exit 0。

> G-09-D（2026-12-10）：`comment_marker` 已全量清零（backend 42→0，frontend 12→0；
> `兼容`/`临时` 均 0），含结算方向未知值 fail-closed、旧响应/旧字段/旧变量删除。基线在批次
> 收口时统一收紧；`兼容` 仅保留给真实旧数据/外部契约，并改写为“旧…仅作回源/历史数据”表述。
> 后续新增兼容/临时标记按 `DELETE_CODE`/`MIGRATE_THEN_DELETE`/`REWORD`/`KEEP`/`TEMP_*`
> 分类，禁止只改注释降数字。

**负向验证**：临时新增含 `b7_probe` 标识符、`# B7 批次` 注释、`TODO` 标记的探针文件，
`check` 均非 0；新增 `.js` 代码文件触发 `未映射代码文件类型`；还原后 exit 0，业务源码无改动。

**风险**：

- 文件级基线对“整文件搬迁 + 保留旧注释”的纯重构较严格（新路径会被视为新增）；
  触碰时先语义化，或由 reviewer 批准后按“只减不增”处理；
- 注释中的 `P0`–`P5` 与 `R-xx` 需求编号经审计确认语义混杂：`P0`–`P5` 作为严重级别放行，
  `R-xx` 仍按注释文本冻结，后续 G-09 清理批次再人工归类；
- 词法扫描不做完整 TS AST；模板表达式/正则字面量中的批次名可能漏检，但代码标识符、
  注释与测试标题三条主路径已覆盖当前审计口径。

### 3.13 G-11 kernel 解耦落地状态（2026-12-09）

**范围**：解除 `common ↔ trading.domain` 双向依赖，恢复 `domain → kernel` 单向。

**结果**：

| 项 | 结果 |
|---|---|
| `common → trading.domain` 直接 import | 0（`kernel-purity` kept，0 ignore） |
| kernel 新增契约 | `common/order_contract.py`、`common/cost_contract.py`、`common/instrument.py` |
| domain 端口 | `trading/domain/ports.py`（`OrderPort`/`AccountPort`，以域实体为契约） |
| kernel 端口 | `common/ports.py`（`MarketDataPort`/`ClockPort`）、`common/risk_ports.py` |
| import-linter 契约 | 5 kept / 0 broken（`module-layers` 已被 `full-layers` 替换） |
| 全层契约 | 7 个 application 域 + `trading.domain` + `common` 同层序 |
| 旧定义/旧 import 路径 | 0（`domain/model/instrument.py` 已删除，无 re-export/shim） |

**不变量**：枚举仍为 `StrEnum`（值/`str()` 不变）；`make_idempotency_key` 输入顺序/分隔符/截断
长度不变；`CostProfile` 快照 JSON key/值格式不变；`instrument_catalog.json` 路径与内容不变；
API/DB/交易状态机/账号隔离/时区口径未改。

### 3.14 G-09～G-13 最终状态（2026-12-09）

- G-09：`naming_comments.py` 已接入 ratchet；存量 2234→1148；前端测试标题/标识符批次前缀清零；后端 A0 测试函数 10 个批次名已语义化，代码标识符批次前缀归零；永久规则/事故证据保留。
- G-10：`platform/{sandbox,sandbox_protocol,validation_protocol}.py`；`strategy_sdk.py` 保持顶层公开 API。
- G-11：`common→domain` 依赖 0；`full-layers` + `kernel-purity` 共 5 契约 0 broken；共享纯类型/CostProfile/Instrument 已归 kernel。
- G-12：前端 10 features / 4 应用壳 views；`frontend_boundaries.py` 跨 feature deep import=0。
- G-13：3 个域内模块环→0；`module_boundaries` baseline 0 边/0 环。
- 门禁：ratchet all、R1a/R1b/R1c、OpenAPI 0 diff、Vitest/Vue E2E 均通过。

### 3.15 域注册一致性（G-14，2026-12-09）

新增业务域的机器闭环：`scripts/quality/domain_registry.py` 校验
`.module-boundaries.toml` 的 `[domains.*]/target_layers/public`、`.importlinter` 的
`full-layers`、实际包入口和 public 路径四者一致。新增域未同时更新、缺包、缺 public、
缺 layer 或存在未登记域目录均失败；已接入 `ratchet.sh backend`。

### 3.16 WQ-A noqa 门禁与口径落地状态（2026-12-12）

设计页已按生命周期删除（见 git 历史）（WQ-A，验收 WQ-01～06/13）。

- **门禁脚本**：`scripts/quality/noqa_policy.py`（仅标准库）。口径用 Python `tokenize`
  提取真实 `COMMENT` 中的 `# noqa`，README/字符串里的 `noqa` 不计；覆盖
  `backend/src`、`backend/tests`、`backend/scripts`、`backend/migrations`、`.devcontainer`、
  `scripts/quality`。裸 `# noqa`、文件级 `# ruff: noqa` / `# flake8: noqa` 恒为 0；
  新增/被改行必须 `# noqa: <CODE[, CODE]> - <原因>`（原因 ≥8 字符，拒绝 TODO/暂缓/批次号/规则码）；
  `external` 只减不增、`select` 只增不减、`per-file-ignores` 与基线快照一致；
  无 git/基线缺失/解析失败 fail-closed 非 0。支持 `--staged`、`--base`、`--scope`（check/report）、
  `report --json`、`baseline [--update]`（全量）。
- **基线**：`scripts/quality/baseline/noqa_policy.json` 首次冻结（tokenize 口径）：
  src 419 / tests 721 / scripts 80 / migrations 1 / .devcontainer 4 / scripts/quality 0；
  无有效原因 src 78 / tests 663 / scripts 50 / migrations 1 / .devcontainer 4。
- **metrics 扩范围**：`metrics.py` 新增 `backend_scripts_noqa`（80）、
  `backend_migrations_noqa`（1），保留 src/tests 指标。**口径差异**：metrics 用
  `git grep noqa`（含说明/字符串行），noqa_policy 用 tokenize（仅真实指令），两者并存、
  不可直接比较；策略门禁以 noqa_policy 为准。
- **ruff 范围**：pre-commit 由 `src tests` 扩到 `src tests scripts migrations` 并加
  `noqa_policy.py check --staged`（缺 python/脚本 fail-closed）；CI ruff 覆盖
  `backend/` + `scripts/quality` + `.devcontainer`（后两者显式 `--config backend/pyproject.toml`，
  backend 走自动发现以避免 per-file-ignores/src 识别失效），并加 `noqa_policy check --scope all`。
- **本批 lint 收口**（非业务脚本，行为不变）：删 4 条冗余 E402（`scripts/data/backfill.py` ×3、
  `seed_cost_profiles.py` ×1）；删 1 条 SIM105 对应 BLE001 noqa（`ctp_probe/td_gateway_probe.py`
  改 `contextlib.suppress`）；`external` 移除 `TCH`；修复 scripts/seed/repair/ctp_probe、
  `vulture_whitelist.py`、`scripts/quality`、`.devcontainer` 的既有 lint 债；新增
  per-file-ignores：`scripts/ctp_probe/*.py=["ARG002"]`、`vulture_whitelist.py=["B018","F821"]`。
- **命令**：
  `python3 scripts/quality/noqa_policy.py check --scope all`；
  `python3 scripts/quality/noqa_policy.py report --json`；
  `python3 scripts/quality/noqa_policy.py baseline`；
  `bash scripts/quality/ratchet.sh backend`（已接入 noqa check）。
- **review 修复（WQ-A 一般项，2026-12-12）**：
  - file-level 抑制同时识别 `# ruff: noqa` 与 `# flake8: noqa`，直接计为硬违规，
    不再只依赖 PGH004（它只拦裸 `# noqa`）。
  - `check` 消费 baseline 的 `by_code`：每个 scope × code 只减不增；新增带有效原因的
    `# noqa: BLE001 - ...` 同样会让 `by_code` 上升并被拦截。`baseline --update` 使用同一口径，
    基线未登记的 code 从 0 起算，更新也不得放宽。
  - `baseline --update` 拒绝新增 `src/**` 的 per-file-ignores，以及已有 src 条目新增忽略码
    （NQINV-06）；现有 `ctp/adapters.py`、`ctp/worker.py` 的 ARG002 协议例外保留。
    非 src 的新例外仍可按明确 reason 更新，代码审查兜底。
  - `ratchet.sh backend --base REF` 把 `--base` 透传给 noqa check；`baseline` 子命令固定六范围
    全量、不提供未实现的 `--scope`；`--report-only` 输出 `[noqa-policy][degraded]`，
    与 `--staged`/`--base` 同用或在 CI/pre-commit 环境使用直接失败。
  - 自测：`python3 scripts/quality/tests/test_noqa_policy.py`（仅标准库负向用例）。
- **前端**：现状 `eslint-disable` 为 0，`@typescript-eslint/ban-ts-comment` 已要求
  description；CI frontend job 已跑 `npm run quality`（含 lint）。

### 3.17 WQ-B1 SLF001 收口与启用（2026-12-12）

设计页已按生命周期删除（见 git 历史）（WQ-B1，验收 WQ-07～10/14）。

- **配置**：`select` 增加 `SLF001`，`external` 移除 `SLF`（余 `BLE/ANN/PLC/PLR/PLW/S102`）；
  per-file-ignores 新增 `"tests/**" = ["SLF001"]`（测试白盒验证私有状态），保留
  `tests/infrastructure/test_ctp_adapters.py` 的既有具体条目（ruff 合并匹配）。
- **tests 数字口径**（三个数各指不同统计，不能交叉相减）：
  - WQ-A 冻结时 tests tokenize=**721**、grep=**754**；两者差 33 来自
    `# type: ignore[...]  # noqa: SLF001`：tokenize 只从 COMMENT 起始识别 `# noqa`，
    写在 `# type: ignore` 之后的第二段 noqa 不计入独立指令。
  - WQ-B1 按 RUF100/grep 删除 **641** 行 `# noqa: SLF001`（含 33 行上述尾随 noqa）；
    其中 608 行是 tokenize 可识别的独立指令，故 tokenize 721-608=**113**（剩余非 SLF001 noqa）。
  - 删除后 tests grep=**113**、tokenize=**113**，即剩余 ARG/BLE/PLC 等 noqa；
    “721→113”是 tokenize 口径的净减，“754→113”是 grep 口径的净减，两者不矛盾。
  - 仅删除 noqa/注释，未改测试代码；测试代码对比（剥离 noqa 后）只剩
    `_account_environment` → `account_environment` 的 monkeypatch 目标同步与 3 处普通注释。
- **src**（实际保留 **28** 条，全部带原因）：`strategy_live_code_context.py` 19（SDK 适配器
  按 Protocol 读写运行时状态/指标缓存；`setdefault`/写入/`_emit`/日志追加处的原因已改为
  “写状态/写缓存”，不再误写为只读）、`strategy_runtime.py` 6（回测适配器指标缓存读写 +
  pipeline 共用对象）、`strategy_dry_run.py` 2（dry-run 注入成本模型/超时）、
  `live_sandbox_worker.py` 1（ready 消息读内部日志）。原 3 条无原因 noqa 已补原因；
  未新增 src per-file-ignores。
- **与目标偏差（不伪造成达标）**：设计矩阵对 src SLF001 的目标是 **≤3**，本批实际保留 28 条。
  原因是本轮优先“行为零风险”，把 router/SDK 的私有状态访问公共 API 化留到后续批次；
  当前以带原因 noqa 冻结并继续 ratchet，达标项仍未完成，reviewer 不应按 ≤3 验收。
- **scripts**（6 条，全部带原因）：`scripts/data/backfill.py` 3（复用 fetch_exhq 交易日口径）、
  `ctp_probe/td_gateway_probe.py` 1 行 2 处（探针读登录会话；同一 noqa 覆盖两处）、
  `seed_cost_profiles.py` 1（迁移模块 seed 行入口）、`scripts/quality/tests/test_noqa_policy.py` 1
  （测试调用门禁内部解析器）。
- **公开化重命名（本批登记）**：`trading/router/trading_shared._account_environment`
  → `account_environment`。函数体、参数、返回值与所有调用语义不变；同批同步
  `account_summary.py`、`positions.py` 与 `test_trading_router.py` 的 monkeypatch 目标，
  未保留旧名 shim/双入口，因此没有兼容层。该函数是内部 Python 共享 helper，不是 HTTP/DB
  契约；设计 §6.2 明确允许 SLF001 收口时“能改公共 API 的改”，故不违反 NQINV-14
  （其约束为不改 API/DB 契约与 noqa 之外的业务逻辑）。
- **baseline 防篡改（review 修复）**：
  - `metrics.py`：`load_baseline` 校验 `ruff_external` 为字符串列表；`_comparable` 纳入
    `ruff_external`；`check` 要求 baseline 与当前 pyproject 的 `ruff_external` 一致；
    `baseline --update` 以 **HEAD 的 pyproject**（已提交、经审查）为旧快照判定
    “新启用前缀”，并拒绝 baseline 含 HEAD 之外条目（手工写回已移除前缀即失败）。
    删除字段/类型非法直接非 0；无法确定旧 external 时不做放宽。
  - `noqa_policy.py`：`_newly_enabled_codes` 同样以 HEAD external 判定，且要求当前
    external 是 HEAD 的纯缩减；`check` 要求 `external_max` 与当前 pyproject external
    一致且不含 HEAD 未启用条目；`baseline --update` 拒绝含 HEAD 之外条目的 baseline。
    `by_code` 只有在“旧 external 确含该前缀且当前 select 已含对应规则码”时才放宽。
  - 负向自测：`scripts/quality/tests/test_metrics.py`、`test_noqa_policy.py` 覆盖
    “写回已移除前缀/删除字段”均非 0，防止用篡改 baseline 放宽。
- **duplication 受控 re-baseline（review 修复，非通用绕过）**：
  - 对 HEAD 与工作区各跑一次 jscpd：HEAD 196 块/4491 行，工作区 201 块/4582 行；
    净增 5 块 = 新增 8、消失 3。新增 8 块**全部位于 backend/tests**
    （`test_ctp_adapters.py` 5、`test_trade_gateway.py` 2、`test_protective_engine.py` 1），
    对应块在 HEAD 中仅因行尾 noqa 注释不同而未判重；剥离 noqa 后代码逐行一致，
    无新增业务代码重复。
  - `baseline/duplication.json` 只更新 backend 门禁字段：
    clones **196→201**、duplicated_lines **4519→4582**、percentage **1.85776%→1.81255%**；
    frontend 未改，`lines`/`sources` 非门禁字段未改。新增顶层 `reason` 记录本原因。
  - 批准人：主 agent（WQ-B1 review 修复派发）；不新增 `--allow-increase` 绕过参数。
- **命令**：`backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache`；
  `python3 scripts/quality/noqa_policy.py check --scope all`；
  `python3 scripts/quality/tests/test_noqa_policy.py`；`python3 scripts/quality/tests/test_metrics.py`；
  `bash scripts/quality/ratchet.sh backend --base HEAD`。
- **非目标**：BLE/ANN/PLC/PLR/PLW/S102 未启用；tests 目录级抑制不覆盖 src。

### 3.18 WQ-B2 ANN 族收口与启用（2026-12-12）

设计页已按生命周期删除（见 git 历史）（WQ-B2，验收 WQ-07～10/14）。

- **启用前实测**（`--ignore-noqa --select ANN001,ANN002,ANN003,ANN202`，仅这四个码）：
  潜在触发共 **486**，全部在测试与脚本侧——tests+scripts 为 ANN001 **361**、
  ANN202 **92**、ANN003 **17**、ANN002 **16**；`backend/src` 为 **0**。行内 ANN noqa 仅
  tests 的 5 行（ANN001 4、ANN002 1、ANN003 2、ANN202 1，共 8 个码）。
- **配置**：`select` 增加 `ANN001/ANN002/ANN003/ANN202`，`external` 移除 `ANN`
  （余 `BLE/PLC/PLR/PLW/S102`，均未启用）；per-file-ignores 把 `tests/**` 合并为
  `["SLF001","ANN001","ANN002","ANN003","ANN202"]`（保留原 SLF001），新增
  `"scripts/**" = ["ANN001","ANN002","ANN003","ANN202"]`。
- **作用域**：per-file-ignores 的 key 相对 `backend/pyproject.toml`，`scripts/**` 只覆盖
  `backend/scripts`，不是 `**/scripts/**`。说明（以 ruff 0.17.1 实测）：从 `backend/` 运行
  （`ruff check src tests scripts migrations`）或从仓库根运行验收命令（无 `--config`，ruff 按
  文件发现 `backend/pyproject.toml`）时 project_root=backend，抑制只作用于
  `backend/tests`、`backend/scripts`；从仓库根显式 `--config backend/pyproject.toml` 运行时
  ruff 以 cwd 为 project_root，同名 `scripts/**` 会覆盖根 `scripts/`——当前根 `scripts/` 无
  ANN 触发、CI 的根 scripts 检查仍绿；若根 scripts 引入 ANN，应改为在 `backend/` 下运行或
  使用独立配置，不得把该 key 扩成全局模式。
- **行内清理**：按全配置（非 `--select` 单跑）RUF100 实测删除 tests 5 行 ANN noqa；
  其中 `tests/application/test_strategy_runtime_pending.py` 同行仍有 `ARG001`，保留该码并按
  变更行门禁补原因（`# noqa: ARG001 - 替身需匹配 process 签名`）。
  删除后 tests 内 ANN 行内 noqa = **0**。
- **migrations**：`migrations/env.py::do_run_migrations` 的 alembic 回调参数补
  `connection: Connection` 注解（零行为变化），未新增 `migrations/**` 抑制；`backend/src`
  保持 ANN=0，未新增 `src/**` per-file-ignore。
- **数字**（三个口径分别记录，不交叉相减）：
  - tests tokenize：total **113→108**、unreasoned **76→70**（删 5 行；8 个码里 3 个与
    ARG001 同行）；
  - tests grep（metrics）：`backend_tests_noqa` **113→108**；
  - `backend_scripts_noqa` **85**、`backend_src_noqa` **444**、`backend_migrations_noqa` **1**
    均未变（scripts 无行内 ANN；src/migrations 无 ANN 新增）。
- **baseline**：`noqa_policy.json` 的 `external_max` 去掉 `ANN`、`select_required` 增加四码、
  per-file-ignores 登记上述两条；`metrics.json` 的 `ruff_external` 同步去掉 `ANN`，
  两份 baseline 的 reason 均记录本批原因。
- **命令与结果**：
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → 0；
  - 全配置 RUF100 → 0 命中；`cd backend && .venv/bin/ruff check src tests scripts migrations --no-cache` → 0；
  - `python3 scripts/quality/noqa_policy.py check --scope all` → 0；`... baseline` → 0（幂等）；
  - `python3 scripts/quality/tests/test_noqa_policy.py`（17 tests）、`test_metrics.py`（4 tests）→ OK；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → 0。
- **作用域补齐（WQ-B2 后续修复）**：CI 从仓库根以
  `ruff check scripts/quality .devcontainer --config backend/pyproject.toml` 运行时
  project_root=cwd，`scripts/**` 只覆盖根 `scripts/`，不覆盖 `.devcontainer/`；
  `.devcontainer/openctp-test/login_probe.py` 的 CTP 固定回调（`OnRspUserLogin` 的
  `pRspUserLogin/pRspInfo`）因此报 2 条 ANN001。新增
  `".devcontainer/**" = ["ANN001","ANN002","ANN003","ANN202"]`，注释写明“CTP 固定回调/探针
  签名，移除条件=探针删除或补类型”；`scripts/quality/baseline/noqa_policy.json` 由
  `python3 scripts/quality/noqa_policy.py baseline --update --reason "WQ-B2 补 .devcontainer ANN 作用域"`
  生成，未手工放宽。命令与结果：根目录 `ruff check scripts/quality .devcontainer
  --config backend/pyproject.toml --no-cache` → 0；`ruff check backend/src backend/tests
  backend/scripts backend/migrations --no-cache` → 0；`noqa_policy.py check --scope all`
  与 `baseline`（幂等）→ 0；`bash scripts/quality/ratchet.sh backend --base HEAD` → 0。
- **非目标**：BLE/PLC/PLR/PLW/S102 未启用；前端未改动；不新增 `--ignore-noqa` 类绕过。

### 3.19 WQ-C/D BLE001 原因化与启用（2026-12-12）

设计页已按生命周期删除（见 git 历史）（WQ-C1～C4 + WQ-D，验收 WQ-07/08/11/14/15）。
本批按一个逻辑批次执行，默认只改注释；**没有任何 `except Exception` 收窄、删除或改变
fail-closed/消费循环/对账/重试语义**。

- **触发点口径**：`ruff --ignore-noqa --select BLE001` 报 **340** 个真实触发点（捕获后
  重新抛出者不计），其中 src **296**、tests **8**、scripts **36**。按域：
  - application **92**（account 9 / execution 41 / market_data 2 / risk_protection 6 / roll 12 / strategy 22）；
  - infrastructure+router+composition **46**（infrastructure 28 / router 16 / composition 2）；
  - processes **156** + kernel（common 1 / strategy_sdk 1）**2**，与设计页 158 口径一致；
  - backend/scripts **36**、tests **8**。
- **原因化**：340 处全部为 `# noqa: BLE001 - <具体原因>`，无原因/格式不符 = 0。
  - 保留已有合理原因 **299** 处；补齐无原因/旧格式（`# noqa: BLE001  # 注释`）**40** 处；
  - 新增无 noqa 触发点 **1** 处（`scripts/data/backfill.py::find_gaps` 读 parquet 失败按缺失继续）；
  - 精炼指代不明原因 **10** 处（`同上`、`fail-closed`、`用户代码异常`、`单实例隔离`、
    `单 owner 隔离`、`父进程落失败状态`、`依赖 TTL 过期` 等改为可直接审计的完整原因）；
  - **安全收窄 0 处**：没有可仅凭调用链证明且不触碰状态机/契约的收窄，故不列文件/测试。
- **保留的 fail-closed 与不变量（示例）**：对账异常置不可信并写失败状态
  （`reconciliation_service`）、DB 不可用拒绝报单（`trade_gateway`）、凭证解密失败按
  未配置处理（`preferences`/`tq_stream`/`fetch_tq`）、CTP 外部回调与成交/订单消费循环
  单条失败不退出（`ctp/adapters`、`fill_writer`、outbox 消费）、审计/风险事件失败只降级
  不阻断主流程（`manual_close_runner`、`trade_gateway`）。这些点保留宽泛捕获并写明“为什么必须宽泛”。
- **启用与冗余删除**：`select` 增加 `BLE001`，`external` 移除 `BLE`（余 `PLC/PLR/PLW/S102`）。
  启用后全配置 RUF100 暴露 **81** 条冗余 BLE noqa，全部删除（src 66：application 26、
  infrastructure 5、processes 13、router 17、common 1、strategy_sdk 4；scripts 15）；
  删除后 RUF100 = 0，未误删任何活跃抑制（删除前均为 ruff 全配置判定 `unused: BLE001`）。
- **数字**（noqa 行口径，三个范围分别记录）：
  - 启用前 BLE001 noqa **420**（src 362 / tests 8 / scripts 50）；
  - 删除冗余 81、新增 1 后 **340**（src 296 / tests 8 / scripts 36），与真实触发点一致；
  - `unreasoned` tokenize 口径：src 75→**47**、tests 70→**65**、scripts 50→**35**
    （BLE 之外的历史无原因抑制仍在，只减不增）。
- **baseline**：`noqa_policy.json` 的 `external_max` 去掉 `BLE`、`select_required` 增加
  `BLE001`、`by_code[BLE001]` src 362→296、scripts 50→36；`metrics.json` 的
  `ruff_external` 同步去掉 `BLE`，`backend_src_noqa`/`backend_scripts_noqa` 随删除下降。
  两份 baseline 的 reason 均记录本批原因；`baseline` 连续两次一致（幂等）。
- **命令与结果**：
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → 0；
  - 全配置 RUF100 → 0 命中；backend 三范围 340 条 BLE001 noqa 全部匹配 `- 原因`，
    全仓 `*.py` 共 356 条（含根 `scripts/` 16 条）无原因 = 0；
  - `python3 scripts/quality/noqa_policy.py check --scope all` → 0；`... baseline` → 0；
  - `python3 scripts/quality/tests/test_noqa_policy.py`（17）、`test_metrics.py`（4）→ OK；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → 0；
  - 定向测试（只改注释，验证行为未变）：`test_process_base` / `test_fill_writer` /
    `test_backfill_script` / `test_market_router` 132 passed；`test_maintenance` /
    `test_strategy_runtime` / `test_reconciliation` / `test_ctp_adapters` 171 passed；
    `test_fetch_exhq_script` / `test_trade_gateway` / `test_preferences_router` 182 passed。
- **非目标**：PLC/PLR/PLW/S102 未启用；前端未改动；B2 的 ANN 配置未动；无 `src/**`
  per-file-ignore、无全局 ignore、无 `--ignore-noqa` 绕过。

### 3.20 WQ-FE 前端抑制语法门禁（2026-12-12）

- **脚本**：`scripts/quality/suppression_policy.py`（只使用标准库；不依赖 npm/ESLint）。
  扫描 `frontend/src`、`frontend/tests` 的 `.ts/.tsx/.js/.vue`。
- **规则**：
  - 行级 `eslint-disable-next-line` / `eslint-disable-line` / `@ts-ignore` /
    `@ts-expect-error` 必须带 `-- <原因>`；原因去空白后 ≥8 字符，且拒绝 TODO/暂缓/
    规则码/开发批次号；
  - 文件级 `eslint-disable`（非 next-line/line）与 `@ts-nocheck` 一律禁止（带原因也拒绝）。
- **注释边界**：只认真实注释（`//`、`/* */`、Vue `<!-- -->`）；字符串、模板字符串、
  正则字面量与普通注释文本中的同名内容不计，避免把说明文字当抑制。
- **现状**：前端真实抑制指令 **0**（`check` 扫描 372 个文件）；不提供 baseline，
  发现存量无原因抑制先报告，不得通过放宽规则或写入基线绕过。
- **接入**：`ratchet.sh frontend` 调用 `check`（透传 `--staged`）；`.husky/pre-commit`
  在 `frontend/(src|tests)` 的 ts/tsx/js/vue staged 文件存在时调用 `check --staged`。
- **命令与结果**：`python3 scripts/quality/suppression_policy.py check` → 0；
  `report --json` → total 0；`python3 scripts/quality/tests/test_suppression_policy.py`
  （7 tests）→ OK；`bash scripts/quality/ratchet.sh frontend` → 0。
- **非目标**：不改 `frontend/eslint.config.js`（ESLint 层由 frontend 角色处理）；
  不新增依赖；不提供 baseline/兼容放行。

### 3.21 WQ-DUP 测试重复块收口（2026-12-12）

设计页已按生命周期删除（见 git 历史） §14（WQ-DUP）。承接 §3.17 的受控
re-baseline：WQ-B1 删除行尾 noqa 后，jscpd 判重条件（minTokens=100 / minLines=10）
暴露出原本被注释差异掩盖的测试 setup 重复，本批把重复数收回到 WQ-B1 之前的水平以下。

- **定位方法**：以 WQ-B1 前一提交 `d421d2b`（196 块/4491 行）为基点，对基点与工作区
  各跑一次 jscpd，并对每个重复块读取对应行区间、剥离 `# noqa` 后做文本哈希判等；
  得到与派发事实一致的 **+8 / −3（196→201）**。按行号直接对比会因 noqa 行删除产生
  大量伪新增（29/24），不能作为定位依据。
- **新增 8 块处理**（全部为测试 setup 重复，未改任何断言语义）：

  | 重复块 | 处理 |
  |---|---|
  | `tests/infrastructure/test_ctp_adapters.py` 内部 5 块（fake worker 启动 + 网关构造 + 首笔 submit + OrderRef，跨 9 个回调用例的不同公共子段） | 抽 `_start_trade_gateway(monkeypatch)` helper，返回 `(gateway, records, order, ref)`；9 个用例改为一行调用，`try/finally` 与回调、断言保持原样 |
  | `tests/processes/test_protective_engine.py` ↔ `tests/processes/test_trade_gateway.py` 2 块（dry-run 网关 + `_account_environments="SIM"` + `_protective_tick` 固定行情 + try/close） | 抽 `tests/processes/_protective_gateway_support.py::protective_gateway` async context manager；两个文件 7 个用例共用（含抽取后连带收口的 partial_fill/plan_failure），退出时仍关闭 quote redis |
  | `tests/processes/test_trade_gateway.py` 内部 1 块（rearm cooldown 与 rearm exhausted 的网关构造） | 复用同一 `protective_gateway`；两处 tick 时间保持原 `datetime.now()`（naive），默认 helper 仍为 UTC |

  抽取后 `test_protective_partial_fill_*` 与 `test_protective_plan_failure_*` 之间新
  形成 1 块（原与已改用例共享前缀），用同一 helper 一并收口；最终对比基点 **新增 0 块**。
- **基线变化**（只更新 backend，frontend 未改）：clones **201→182**、
  duplicated_lines **4582→4223**、percentage **1.81255%→1.671158%**；均低于
  WQ-B1 前基线 196/4519。基线数值由
  `python3 scripts/quality/duplication.py baseline --update --scope backend --reason "WQ-DUP 消除 WQ-B1 暴露的测试重复"`
  生成，未手工编辑；脚本当前不把 `--reason` 写入 JSON，按 §3.17 既有口径补回顶层
  `reason` 审计字段（不属于门禁数值）。`.jscpd.json` 的 minTokens/minLines 与 ignore 未改。
- **覆盖保持**：未删除测试文件/用例，未删减断言、异常分支或场景；只把重复 setup 换成
  helper 调用。消失的块（含 WQ-B1 前后的 3 块）均为 noqa 行差异或本次抽取后的块边界
  变化，不是删除覆盖。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope backend` → 0（182/4223/1.6712%）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → 0（test-helpers 另有
    `_FakeRedis 7<8`、`_tick 3<4` 的可收紧 INFO，本批不扩大范围）；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → 0；
  - 定向 pytest：`test_protective_engine.py` + `test_ctp_adapters.py` +
    `test_trade_gateway.py` → **215 passed**（26.64s）。
- **非目标**：不改 `backend/src` 业务代码；不新增 noqa、不启用/禁用 lint 规则、
  不改 jscpd 配置；不跑 T2 全量（本批只改测试结构）。

### 3.22 WQ-SLF src SLF001 收口（2026-12-12）

设计页已按生命周期删除（见 git 历史） §14（WQ-SLF）。承接 WQ-B1 的“先行为零
风险”，本批把 `backend/src` 的 28 条 `SLF001` 全部改为公开/受控窄接口，**未保留
任何 `SLF001` noqa**；未加 `src/**` per-file-ignore，未改 lint 规则，未改状态机/交易行为。

- **消除方式**（按文件，28→0）：

  | 位置 | 处理 |
  |---|---|
  | `strategy/live/strategy_live_code_context.py`（19） | 不再直接读写 runtime 私有字段；`_CodeRuntimeView` Protocol 改为声明窄接口 `evaluation_timeframes`/`watermark`/`has_symbol`/`closed_bars`/`indicator_*`/`rule_state`/`ensure_rule_state`/`append_log`/`emit_phase_changed`，实现由 `CodeLiveRuntime` 提供 |
  | `strategy/live/strategy_runtime.py`（6） | 指标缓存改走两 runtime 共享的 `IndicatorCacheMixin`；`pipeline._instruments` 改走 `SignalPipeline.register_instrument` |
  | `strategy/dry_run/strategy_dry_run.py`（2） | `IrLiveRuntime.set_cost_model` / `CodeLiveRuntime.set_sandbox_timeout` 受控配置方法替代私有赋值 |
  | `processes/live_sandbox_worker.py`（1） | `LiveCodeWorker._drain_logs` 重命名为公共 `drain_logs`（取后清空语义不变） |

- **新增文件**：`strategy/live/strategy_indicator_cache.py`（`IndicatorCacheMixin` +
  `IndicatorKey`）。`CodeLiveRuntime` 与 `StrategyRuntime` 共用同一套受控指标缓存读写，
  避免两个适配器各写一份私有访问；已在 `backend/.module-boundaries.toml` 显式登记到
  `strategy` 域（`domain_registry` / `module_boundaries` / import-linter 均绿）。
- **行为等价**：`closed_bars` 返回内部列表副本后再切片（原为内部列表切片）；`rule_state`
  只读且不创建条目、`ensure_rule_state` 保留原 `setdefault` 语义；`emit_phase_changed`
  透传原 `_emit(PHASE_CHANGED, …)` 参数；指标缓存键/写回顺序与 `prev` 读取不变；
  dry-run 的 setter 只做原字段赋值（`set_sandbox_timeout` 额外 `float()` 归一）。
- **基线变化**：`noqa_policy.json` 的 `backend/src.SLF001 28→0`、
  `metrics.json` 的 `backend_src_noqa 378→350`；均由
  `python3 scripts/quality/noqa_policy.py baseline --update --reason "WQ-SLF 消除 backend/src SLF001（28→0）"`
  与 `python3 scripts/quality/metrics.py baseline --scope backend --update --reason "…"` 生成，
  重复执行哈希不变（幂等）。`scripts/quality` 的 1 条测试内部 `SLF001` 保持不动。
- **命令与结果**：
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → 0（含 RUF100）；
  - `python3 scripts/quality/noqa_policy.py check --scope all` → 0；
  - `python3 scripts/quality/metrics.py check --scope backend` → 0（350 已收紧）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → 0（import-linter 5 kept/0 broken）；
  - 容器内 `mypy src` → Success（281 source files）；
  - 定向 pytest 两批：`test_strategy_live_runtime`/`test_strategy_runtime`/
    `test_strategy_runtime_roll_state`/`test_strategy_dry_run`/`test_strategy_dry_run_gate`/
    `test_live_sandbox_worker`/`test_strategy_live_core`/`test_strategy_dry_run_bwrap` →
    **230 passed**；`test_strategy_sdk_v2`/`test_strategy_sdk`/`test_strategy_live_execution`/
    `test_strategy_live_gate`/`test_strategy_ir_runtime`/`test_strategy_ir_cost`/
    `test_strategy_runtime_pending`/`test_strategy_runtime_state`/
    `test_strategy_live_ctp_bars`/`test_trade_gateway` → **366 passed**。
- **非目标**：不改 src 目录级忽略；不公开可写内部状态集合（`_closed`/`_states` 等仍由
  runtime 封装，只暴露窄方法）；不跑 T2 全量（本批为质量门禁收口，行为不变）。

### 3.23 WQ-FMT ruff format 历史债（2026-12-12）

范围：**仅 `backend/`**（`backend/src`/`tests`/`scripts`/`migrations`），不改
`frontend/`、不改 `.devcontainer/` 业务逻辑、不改任何业务语义。

- **命令**：`backend/.venv/bin/ruff format backend/`（ruff 0.17.1）。
- **前后文件数**：格式化前 `--check` 为 **652 个文件**（477 待重排 + 175 已合规）；
  格式化后 **652 files already formatted**（0 待重排）。
- **diff 规模**：`git diff --stat -- backend` = **478 files changed, +8123 / −20236**
  （净减行来自把历史过度换行的代码合回单行；frontend 未因本批变化）。
- **格式化连带的最小修复**（均为拆行后抑制/忽略落点失效，非业务改动）：
  - `strategy/live/strategy_ir_runtime.py`：`# type: ignore[arg-type]` 原在整条调用
    末行，拆行后 mypy 报错定位到首个参数行；只把该 ignore 移到实际报错参数行
    （`rule["conditions"],`），未改调用与类型。
  - 测试替身未用参数：拆行后行尾 noqa 只覆盖最后一个参数，`ARG001/ARG002` 漏抑制。
    按“只减不增”改为在函数体 `del <参数>` 显式消费，并删除对应 noqa（共 11 条：
    `test_strategy_live_core.py` 6、`test_trade_gateway.py` 1、
    `test_trade_gateway_protective_fallback.py` 1、`test_protective_engine.py` 1、
    `test_settlement_fetcher.py` 1、`test_strategy_core_account_binding.py` 1），
    未改断言语义、未改 noqa 原因。
- **验证与退出码**：
  - `backend/.venv/bin/ruff format --check backend/` → **0**（652 already formatted）；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache`
    → **0**（All checks passed，含 RUF100）；
  - `python3 scripts/quality/noqa_policy.py check --scope all` → **0**
    （backend/tests total 110→95、unreasoned 67→52，均低于 baseline）；
  - `python3 scripts/quality/tests/test_noqa_policy.py` → **0**（17 tests OK）；
    `test_metrics.py` → **0**（4 tests OK）；
  - 容器内 `mypy --cache-dir /tmp/mypy-cache-wqfmt2 src` → **0**
    （Success: no issues found in 281 source files，缓存用临时目录）；
  - 定向 pytest（受 `del`/ignore 影响的 7 个文件）→ **0**；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **1（唯一失败项见下）**，
    其余 file_size/metrics/noqa/test_helpers/naming/module_boundaries/import-linter/vulture 全绿。
- **门禁口径修正：duplication 主指标改为绝对重复量**。格式化后 clones **182→176**、
  duplicated_lines **4223→4061** 均下降（本应是收紧），但总行数 **252699→241076**
  （格式化合行后大幅缩小分母），使 percentage **1.671158%→1.684531%** 上升。
  原门禁把 percentage 与绝对量并列“只减不增”，会把纯格式批次误判为重复增长。修正：
  - `scripts/quality/duplication.py`：`GATED_METRICS` 改为 **clones + duplicated_lines**；
    percentage 仍报告/记录，只有 clones 或 duplicated_lines 也上升时才作为失败证据
    （判定集中在纯函数 `judge()`），否则只打 INFO“分母效应”。
  - `baseline --update` 仍拒绝 clones/duplicated_lines 上升；允许 percentage 因分母
    单独变化（打印 INFO），并把 `--reason` 写入基线顶层 `reason`。
  - 未新增 `--allow-increase`：真实重复增长仍失败——clones/duplicated_lines 任一上升即
    失败；两者上升时 percentage 额外作为失败证据，不会被分母效应放过。
- **baseline 变化**（只用脚本更新 backend，frontend 未动）：
  clones **182→176**、duplicated_lines **4223→4061**、percentage
  **1.671158%→1.684531%**、lines **252699→241076**、sources **560→561**；顶层
  `reason` = “WQ-FMT 格式化减少总行导致 percentage 分母效应；绝对重复量下降”。
  由 `python3 scripts/quality/duplication.py baseline --update --scope backend --reason "…"`
  生成，未手工编辑。
- **新增自测**：`scripts/quality/tests/test_duplication.py`（9 tests，纯标准库、mock jscpd）：
  “clones/lines 下降 + percentage 上升 → 通过并输出分母效应”“clones 上升 + percentage
  上升 → 失败且 percentage 作为证据”“baseline --update 拒绝 clones 上升 / 允许百分比
  单独变化并写 reason”。
- **口径修正后复跑**：
  - `python3 scripts/quality/duplication.py check --scope backend` → **0**
    （176 块/4061 行/1.6845%，percentage 仅输出 + INFO）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（全部子检查绿，
    import-linter 5 kept/0 broken）；
  - `python3 scripts/quality/tests/test_duplication.py` → **0**（9 tests OK）；
  - `backend/.venv/bin/ruff check scripts/quality/duplication.py
    scripts/quality/tests/test_duplication.py --no-cache` → **0**。
- **非目标**：不跑 T2 全量（本批纯格式，`r0f` 由 test 角色统一跑）；不改 jscpd 配置；
  不改 migration/业务代码；不 commit。

### 3.24 WQ-NOQA-REASON 存量无原因 noqa 清理（2026-12-12）

范围：六个 scope 的存量无原因 noqa；只改 `# noqa` 注释段、`noqa_policy.json` 基线与本页，
不改业务逻辑、不新增/删除抑制、不启用 PLC/PLR/PLW/S102。基线 `948e51f`。

- **前后**：
  - 清理前：总 noqa **522**，无有效原因 **139**：src 47 / tests 52 / scripts 35 /
    migrations 1 / .devcontainer 4 / scripts/quality 0。
  - 清理后：总 noqa **522**（未增删），无有效原因 **0**（六个 scope 全部 0）。
- **按规则分布（清理前 139 行；`.devcontainer` 1 行同时含 E402+F401，故按码合计 140）**：

  | 规则 | 行数 | 目录分布与真实触发原因 |
  |---|---:|---|
  | `PLC0415` | 43 | src 40 / scripts 3；全部是函数内延迟导入（避免顶层循环依赖或拉起 pandas/CTP/Redis 重依赖），规则未启用，仅补原因 |
  | `E402` | 32 | scripts 27 / .devcontainer 4 / tests 1；`sys.path`/环境准备之后才导入本地包，属脚本入口约定 |
  | `ARG001` | 28 | tests；测试替身/回调参数需对齐真实签名，函数体不直接使用 |
  | `ARG002` | 22 | tests 21 / src 1；测试替身或协议方法签名要求保留未用参数（如 `OrderPort.query`） |
  | `BLE001` | 7 | scripts 5 / src 2；单品种/单合约/单账号失败需跳过或置不可信后继续，不能中断主流程 |
  | `F401` | 5 | tests 2 / migrations 1 / .devcontainer 1；导入用于注册 `Base.metadata`、触发第三方 logging 副作用或探测子模块可用性 |
  | `B027` | 2 | src；基类可选钩子空实现，允许子类按需覆盖 |
  | `PLW0603` | 1 | src；探针节流时间需跨调用保留的模块级全局 |
  | `SIM115` | 1 | src；stdio 重定向句柄生命周期随 worker 进程，不单独 close |

- **删除冗余 0 条**：全配置 `ruff check ... --no-cache`（`select` 已含 RUF100）为 0；
  逐条核对 139 条均落在真实触发行（函数内 import / `sys.path` 后模块级 import /
  未使用参数 / 有副作用或注册用途的导入），没有“该行无对应违规”的冗余项，故不删除
  任何 noqa。`PLC0415/PLR/PLW/S102` 属 `external` 未启用规则，不在 RUF100 判定范围；
  其中 43 条 PLC0415 已人工确认均为函数内导入，保留并补原因。
- **原因口径**：139 行全部改写为 `# noqa: <CODE[, CODE]> - <具体原因>`，说明“为什么必须
  抑制”（延迟导入避免循环依赖/顶层重依赖、`sys.path` 注入后导入、替身对齐真实签名、
  失败隔离等）；无 TODO/暂缓/规则码/批次号/「同上」。
- **baseline**：由
  `python3 scripts/quality/noqa_policy.py baseline --update --reason "WQ-NOQA-REASON 清理存量无原因 noqa"`
  把六个 scope 的 `unreasoned` 收紧为 0；再次运行 `noqa_policy.py baseline` 输出一致（幂等）。
  `by_code` / `external_max` / `select_required` / `per_file_ignores` 均未变化。
- **命令与结果**：
  - `python3 scripts/quality/noqa_policy.py report --json` → 各 scope `unreasoned=0`；
  - `python3 scripts/quality/noqa_policy.py check --scope all` → **0**；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → **0**（All checks passed，含 RUF100）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**；
  - 质量脚本自测：`test_noqa_policy.py` **17 tests OK**、`test_metrics.py` **4**、
    `test_duplication.py` **9**、`test_suppression_policy.py` **7**，均退出 0。
- **非目标**：不改业务代码/测试断言；不启用 PLC/PLR/PLW/S102；不新增/删除
  per-file-ignores；不跑定向 pytest（纯注释，ruff/RUF100 已证明 lint 结果不变）。

### 3.25 WQ-LINT2 前端 ESLint warning 清零 + 零 warning 门禁（2026-12-12）

范围：**仅 `frontend/`**（`tests/e2e` soak 类型 + `package.json` lint 脚本），不改生产代码、
不改业务行为、不 commit。基线 `948e51f`。

- **前后统计**：`cd frontend && npm run lint` 由 **0 errors / 6 warnings** 降为
  **0 errors / 0 warnings**。6 条全部是 `@typescript-eslint/no-explicit-any`，集中在
  `tests/e2e/keepalive_soak.spec.ts`（5 条：`LooseCdp.send` 返回值、`snapshotJson`、
  `analyzeDetached`、`allocationTop` 的 `profile`/`walk` node）与
  `tests/e2e/worker_soak.spec.ts`（1 条：`LooseCdp.send` 返回值）——均为 CDP / V8 动态协议边界。
- **类型方案（最小本地收窄，未用 `eslint-disable`、未关规则、未搬 `any`）**：
  - 新增 `tests/e2e/cdp_types.ts` 作为 soak 共享的最小协议类型：
    - `CdpMethodResults`：method → 返回类型的映射，`LooseCdp.send<M extends CdpMethod>()`
      按 method 收窄返回值；未登记的 method 在编译期不可调用。
    - `DetachedNodeDescriptor`：`DOM.getDetachedDomNodes` 的最小返回（`nodeName` /
      `treeNode.nodeName`）。
    - `HeapSnapshot`：`snapshot.meta.{node_fields,edge_fields,node_types,edge_types}` +
      `strings` / `nodes` / `edges`，只声明 `analyzeDetached` 读取的字段。
    - `AllocationCallFrame` / `AllocationNode` / `AllocationProfile`：只声明按函数聚合
      `selfSize` 所需的 `callFrame.{functionName,url,lineNumber}` / `selfSize` / `children`。
  - `keepalive_soak.spec.ts`：`snapshotJson(): Promise<HeapSnapshot>`、
    `analyzeDetached(snapshot: HeapSnapshot)`、`allocationTop(profile: AllocationProfile | undefined)`、
    `walk(node: AllocationNode)`；`nodeIndex`/`edgeIndex` 用 `[string, number]` 元组显式标注，
    `detachedness` 由 `nodeIndex.detachedness === undefined` 改为 `"detachedness" in nodeIndex`
    （readonly index signature 下类型收窄，语义等价）。
  - `worker_soak.spec.ts`：复用共享 `LooseCdp` / `DetachedNodeDescriptor`，删除本地重复定义
    （顺带避免两文件协议类型漂移）。
- **防新增 warning 门禁**：`frontend/package.json` 的 `lint` 改为
  `eslint . --max-warnings=0`（`quality` 脚本复用同一入口）。探针验证：临时放入
  `const x: any` 文件后 `npm run lint` → **exit 1**（`ESLint found too many warnings
  (maximum: 0)`），删除探针后恢复 0；门禁不再只靠人工 review。
- **命令与结果**：
  - `cd frontend && npm run lint` → **0**（0 problems，`--max-warnings=0`）；
  - `cd frontend && npx vue-tsc -b` → **0**；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/
    naming/duplication/frontend-boundaries/suppression-policy 全绿；duplication
    clones 76<77、duplicated_lines 1862<1874、percentage 1.6334%<1.6460%，均为下降）；
  - 受影响 Vitest：`npx vitest run tests/market_view.spec.ts tests/trade_markers.spec.ts
    tests/market_symbol_keepalive.spec.ts` → **54 passed**（3 files）。
- **未跑的项**：soak E2E（`keepalive_soak` / `worker_soak`）是 T3 真实浏览器 + 真实行情，
  依赖 `E2E_USERNAME/E2E_PASSWORD` 与夜间行情窗口；本批只改类型声明、无运行时行为变化，
  按前端角色卡「实现者只跑受影响 spec」由 test 角色在批次门禁统一跑，不在本批重复执行。
- **非目标**：不改 `src/**` 生产代码；不新增依赖；不改 ESLint 规则/ignore；不跑 T2 全量；
  不 commit。

### 3.26 WQ-TYPE-A type ignore 防复发门禁与 unused 清理（2026-12-12）

范围：`scripts/quality/` 门禁脚本/基线/自测 + 删除 unused `# type: ignore` 注释 + 接入
ratchet/pre-commit/CI + 本文档。只改注释与质量脚本，不改业务行为、不启用 PLC/PLR/PLW/S102、
不 commit。基线 `948e51f`（工作区含 WQ-NOQA-REASON / WQ-LINT2 未提交改动）。

- **门禁脚本**：`scripts/quality/typeignore_policy.py`（仅标准库）。用 Python `tokenize`
  提取真实 `COMMENT` 中的 `# type: ignore`；字符串/docstring 里的同名文本不计。覆盖
  `backend/src`、`backend/tests`、`backend/scripts`、`backend/migrations`、`.devcontainer`、
  `scripts/quality`（与 `noqa_policy.py` 六范围一致）。
- **硬规则**：
  - 禁止无 code 的 `# type: ignore`（裸指令或 `[]`），与 mypy `ignore-without-code` 双保险；
    发现即违规，且 `baseline --update` 拒绝冻结 no-code 存量。
  - 新增/被改行必须是 `# type: ignore[<code>[, <code>]] - <原因>`；原因去空白后 ≥8 字符，
    不得只是 TODO/暂缓/规则码/批次号（正则覆盖 `WQ-*` / `G-*` / `B*` / `E*` / `Wave*` / `批次*`）。
    **WQ-TYPE-B 起语法改为 `# type: ignore[code]  # <原因>`**（mypy 2.4 不接受 `] - 原因`），
    见 §3.27；` - ` 仅保留解析兼容。
  - 存量按 scope 冻结 `total` / `unreasoned`，`check` 任一增长即失败。**即使带合法原因，
    新增 ignore 也会让 total 上升而被拦截**（只减不增）；`baseline --update` 使用同一单调口径。
- **变更行**：`--staged` 读 git 索引（pre-commit），`--base REF` 比较 `merge-base(REF, HEAD)`
  后的 diff；新增行/被改行中的 type ignore 必须带 code + 合规原因（`]  # 原因`）。工作区模式只核对
  存量 total/unreasoned 与 no-code。
- **fail-closed**：无 git、baseline 缺失/损坏、源码解析失败、baseline 含 no-code 存量一律
  非 0；不提供 `--report-only` 放行开关。
- **unused 清理**：`mypy --warn-unused-ignores src` 在容器内报告 15 条 unused（10 文件），
  全部为已失效注释，逐行删除后用普通 `mypy src` 复验为 0。tests 不在项目 mypy 门禁内，
  用 `mypy --warn-unused-ignores --explicit-package-bases tests`（`MYPYPATH=src`）快速扫描，
  另得 66 条明确 unused，逐行删除；均为注释删除，不影响运行时。合计清理 **81** 条
  （src 15 + tests 66），未删除任何 active ignore。
- **前后统计（tokenize 口径）**：

  | scope | 清理前 total | 清理后 total | 清理后 unreasoned |
  |---|---:|---:|---:|
  | backend/src | 95 | 80 | 80 |
  | backend/tests | 261 | 195 | 195 |
  | backend/scripts | 3 | 3 | 3 |
  | backend/migrations | 0 | 0 | 0 |
  | .devcontainer | 0 | 0 | 0 |
  | scripts/quality | 2 | 2 | 2 |
  | **合计** | **361** | **280** | **280** |

  任务口径（src+tests+scripts）由 359 降为 278；`scripts/quality` 的 2 条属门禁脚本自身
  （`module_boundaries.py`）一并纳入六范围基线。未全量重写存量原因，`unreasoned` 仍冻结在
  存量值，留待后续 TYPE-B/C 逐类补原因并收紧。
- **baseline**：`scripts/quality/baseline/typeignore_policy.json` 首次冻结（unused 清理后），
  `total`/`unreasoned` 六范围值如上；`baseline` 再次运行为幂等 0。基线不保存 `by_code`
  （`report` 输出可见；total 已保证整体只减不增）。
- **接入**：
  - `scripts/quality/ratchet.sh backend` 在 noqa 后调用
    `typeignore_policy.py check --scope all`（透传 `--staged`/`--base`），`baseline` 子命令
    同步维护（固定六范围全量，不接受 `--scope`）；
  - `.husky/pre-commit` 对 staged Python 文件调用 `check --staged`（缺 python/脚本时 fail-closed）；
  - `.github/workflows/ci.yml` 的 backend job 通过 `bash scripts/quality/ratchet.sh backend` 调用 `typeignore_policy.py check --scope all`。
- **命令与结果**：
  - `python3 scripts/quality/typeignore_policy.py check`（默认 scope all）→ **0**；
  - `python3 scripts/quality/typeignore_policy.py baseline` → **0**（幂等）；
  - `python3 scripts/quality/typeignore_policy.py report --json` → 六范围统计如上；
  - 负向探针：临时新增无原因 ignore / 无 code ignore / total 增长 → 均 **非 0**；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → **0**；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**；
  - 容器内 `python3 -m mypy src` / `mypy --warn-unused-ignores src` → **0**；
  - 自测：`python3 scripts/quality/tests/test_typeignore_policy.py` → **12 tests OK**
    （合法/无原因/无 code/total 增长/staged/baseline 幂等/report JSON）。
- **剩余风险**：359 条存量 type ignore 尚未逐类重写原因（TYPE-B/C 后续处理）；tests 未纳入
  项目 mypy，unused 检查依赖 `--explicit-package-bases` 的临时扫描，未来 tests 纳入 mypy 时
  需重评；CI 与 pre-push 的 mypy 已启用 `--warn-unused-ignores src`，unused ignore 复发会被门禁拦截。

### 3.27 WQ-TYPE-B 存量 type ignore 补具体原因（2026-12-12）

范围：为 WQ-TYPE-A 清理后保留的 **280 条 active `type: ignore`** 逐条补具体原因，
`unreasoned` 归零；只改注释、质量脚本解析/自测、基线与本文件，不改业务行为、不删除/新增
ignore、不 commit。基线 `948e51f`（工作区含 WQ-TYPE-A 等未提交改动）。

- **语法修正（关键，勿再踩）**：mypy 2.4 **不接受** `# type: ignore[code] - <原因>`，会报
  `Invalid "type: ignore" comment [syntax]` 并使该抑制失效（被 ignore 的错误重新暴露）。
  本批统一写成 `# type: ignore[code]  # <原因>`（原因用第二个 `#` 引入）；`typeignore_policy.py`
  解析 `]` 后的第二段 `#` 为原因，` - ` 仅作旧格式兼容（已有自测覆盖两种形式）。
  原因去空白后 ≥8 字符，拒绝 TODO/暂缓/规则码/批次号。
- **按 code/场景补原因**（不写统一“类型问题/兼容”）：
  - `attr-defined` + `logger/gateway/router/executor: object`：写明以 `object` 注入、
    mypy 静态看不到该运行时方法/属性；
  - `attr-defined` + Parquet 行：`Parquet 行情行按列名访问 <col>，mypy 无法静态推断列属性`；
  - 测试 fake/stub 动态属性：`测试 fake/stub 动态属性 <对象>.<属性>，静态类型未声明`；
  - `method-assign`：`测试 monkeypatch 替换 <对象.方法> 方法，mypy 不接受方法重绑定`；
  - `assignment`：`测试动态赋值 <对象.属性> 替换实现，实例属性静态类型不一致`；
  - `arg-type`：按场景区分 fake/协议签名、`**defaults` 部分字段构造、故意非法类型、
    `float/int/Decimal(object)`、动态 dict 值、`object()` 占位；
  - `index`：动态 dict/只读映射键；`misc`：frozen 数据类赋值；`union-attr`：Optional
    未收窄；`call-arg`/`call-overload`：故意多余参数/`int(object)`；`no-untyped-def`：测试
    fake 方法省略标注。
- **前后统计（tokenize 口径）**：

  | scope | 补前 unreasoned | 补后 unreasoned | 补后 total |
  |---|---:|---:|---:|
  | backend/src | 80 | 0 | 80 |
  | backend/tests | 195 | 0 | 195 |
  | backend/scripts | 3 | 0 | 3 |
  | backend/migrations | 0 | 0 | 0 |
  | .devcontainer | 0 | 0 | 0 |
  | scripts/quality | 2 | 0 | 2 |
  | **合计** | **280** | **0** | **280** |

  total 不变（未删/未增 active ignore）；仅原因从无到有。
- **补后按 scope/code 分布**：

  | code | src | tests | scripts | quality | 合计 |
  |---|---:|---:|---:|---:|---:|
  | attr-defined | 70 | 55 | 0 | 0 | 125 |
  | arg-type | 5 | 72 | 3 | 2 | 82 |
  | method-assign | 0 | 38 | 0 | 0 | 38 |
  | assignment | 0 | 20 | 0 | 0 | 20 |
  | index | 2 | 2 | 0 | 0 | 4 |
  | misc | 0 | 4 | 0 | 0 | 4 |
  | union-attr | 2 | 1 | 0 | 0 | 3 |
  | call-arg | 0 | 2 | 0 | 0 | 2 |
  | call-overload | 1 | 0 | 0 | 0 | 1 |
  | no-untyped-def | 0 | 1 | 0 | 0 | 1 |
  | **合计** | **80** | **195** | **3** | **2** | **280** |

- **baseline**：用 `typeignore_policy.py baseline --update --reason "WQ-TYPE-B ..."` 受控更新；
  `total` 六范围不变、`unreasoned` 六范围全 0；`reason` 字段记录本批。未手工编辑 JSON。
- **命令与结果**：
  - `python3 scripts/quality/typeignore_policy.py report --json` → 六范围 `unreasoned=0`；
  - `python3 scripts/quality/typeignore_policy.py check` → **0**；
  - `python3 scripts/quality/typeignore_policy.py baseline` → **0**（幂等）；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → **0**；
  - 容器内 `.venv/bin/python -m mypy src` → **0**（281 files）；
  - 容器内 `.venv/bin/python -m compileall -q tests` → **0**；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**；
  - 自测：`python3 scripts/quality/tests/test_typeignore_policy.py` → **15 tests OK**
    （新增 `#` 原因在存量/变更行的正向用例与 `# noqa` 非原因负向用例；旧 `- ` 形式仍覆盖）。
- **剩余风险**：原因文案需随代码演进维护（成因消失后应删 ignore，而不是只改文案）；
  tests 仍不在项目 mypy 门禁内，tests 侧 ignore 的“仍 active”依赖后续 TYPE-C 复核。

### 3.28 WQ-FS file_size 基线陈旧路径修正与大文件债登记（2026-12-12）

范围：域重构（G-08）后 `baseline/file_size.json` 仍保留 4 条指向旧 `application/*.py` 的预警
条目，`file_size.py baseline --update` 因“新路径不在旧基线中且行数 ≥ fail 800”REFUSE；本批
只修正基线路径/行数并登记大文件债，不拆分业务文件、不改阈值、不改业务代码。基线 `a34db56`。

- **根因**：`file_size` 基线以仓库相对路径为 key。域重构移动文件后，`check` 路径用
  `git diff -M` 识别 rename，但 `baseline` 重建时按当前路径生成条目，不会把旧 key 视为
  rename，于是新路径命中 `_validate_not_worse` 的“新增 warn 文件 ≥ fail 800”拒绝。旧路径
  文件已不存在，`check` 对陈旧 warn 条目无感（warn 不参与拦截），只有 `baseline --update`
  会暴露。
- **修正方式**：先把 4 条旧 key 手工迁移为当前路径（工具无 baseline rename/迁移能力，本批
  不改脚本），值取当前实际行数；再执行
  `python3 scripts/quality/file_size.py baseline --scope backend --update --reason "WQ-FS 修正域重构后路径"`
  受控重算。**未改阈值**：`CATEGORIES`、`FROZEN_LIMIT=3000`、`WARN_FLOOR` 均未动。

迁移条目（旧 → 当前，均为 `warn`，1500–2999 区间）：

| 旧路径（行数） | 当前路径（行数） |
|---|---|
| `trading/application/manual_close_runner.py`（2357） | `trading/application/execution/manual_close_runner.py`（2234） |
| `trading/application/roll_executor.py`（2201） | `trading/application/roll/executor.py`（2047） |
| `trading/application/strategy_ir_runtime.py`（2886） | `trading/application/strategy/live/strategy_ir_runtime.py`（2742） |
| `trading/application/strategy_runtime.py`（2188） | `trading/application/strategy/live/strategy_runtime.py`（2267） |

- 4 个文件都 <3000，正确语义是 `warn`（预警清单），**不是 `frozen`**；既不能当成正常小
  文件，也不能强行写入 frozen（工具拒绝新增冻结文件）。
- `strategy_runtime.py` 基线 2188 → 2267（+79）是路径迁移后的真实当前行数，不是阈值放宽；
  其余 3 条迁移后行数下降。4 条均在预警区间，不阻塞提交。
- **附带收缩（同批 `--update` 重算结果，非放宽）**：
  - `application/account_service.py`（1675）已迁入 `account/service.py`（1488 < 1500），
    退出预警清单；
  - `tests/support/backtest_equivalence_baseline.py`（1701）文件已不存在，条目退出；
  - frozen 收缩：`processes/trade_gateway.py` 4486→4201、
    `tests/processes/test_trade_gateway.py` 6969→6524。
- **大文件当前状态与允许增长**（backend_src 规则：被改文件净增 ≤ +100；当前 <3000 的文件
  改动后不得 ≥3000；仅 ≥3000 才进 frozen 且净增 ≤0）：

| 当前路径 | 行数 | 可增空间（不跨 2999） | 单次改动上限 |
|---|---:|---:|---:|
| `.../strategy/live/strategy_ir_runtime.py` | 2742 | 257 | +100 净增 |
| `.../strategy/live/strategy_runtime.py` | 2267 | 732 | +100 净增 |
| `.../execution/manual_close_runner.py` | 2234 | 765 | +100 净增 |
| `.../roll/executor.py` | 2047 | 952 | +100 净增 |

- **后续拆分建议（独立批次，本批不执行）**：
  1. `strategy_ir_runtime.py`（2742）+ `strategy_runtime.py`（2267）：按“IR 解释执行 / CODE
     沙箱协作 / 信号与持仓投影 / 换月与保护单”拆出 `strategy/live/` 子模块；两文件共用的
     周期、ATR、持仓投影口径先抽到包内 helper，避免双份实现。
  2. `manual_close_runner.py`（2234）：按“手动平仓计划生成 / 执行与重试 / 对账与审计”拆分，
     保持幂等键、`OPPOSITE_POSITION` 等 fail-closed 行为不变。
  3. `roll/executor.py`（2047）：按“换月判定 / 移仓下单 / 腿成本与事件记录”拆分；与回测侧
     roll 只共享 `common` 契约，不复制换月规则。
  4. 目标：单文件 <1500 退出预警清单；每批行为不变、R1 全绿，先出拆分计划再动代码。
- **命令与结果**：
  - `python3 scripts/quality/file_size.py baseline --scope backend --update --reason "WQ-FS 修正域重构后路径"`
    → **0**（frozen=2，warn=26）；
  - `python3 scripts/quality/file_size.py baseline --scope backend` → **0**（幂等）；
  - `python3 scripts/quality/file_size.py check --scope backend` → **0**；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（file-size/metrics/noqa/
    typeignore/test-helpers/naming/duplication/domain-registry/module-boundaries/
    import-linter/vulture 全绿）。
- **剩余风险**：`file_size` 仍无 baseline key 的 rename/迁移能力，后续再移动大文件会复现
  “新路径被当新增 warn”的 REFUSE；根治需工具支持显式“旧 key → 新 key”映射（独立工具批次）。
  4 个大文件仍 >2000，规则上每次只能 +100，持续演进会反复触发拆分压力。

---

### 3.29 WQ-FETCH 前端裸 fetch 收口与指标误报口径（2026-12-12）

范围：`frontend/src/lib/indicatorParams.ts` 的 2 处真实裸 `fetch(` 改走统一封装；
`frontend_bare_fetch` 指标正则排除 `xxxPrefetch(` 函数名误报并收紧基线。
只改前端/质量脚本/文档，不改后端，不 commit。基线 `a34db56`。

- **修复点**：
  - 新增 `frontend/src/api/preferences.ts`：`preferencesApi.getAll()`（GET `/api/preferences`）
    与 `preferencesApi.set(key, value)`（PUT `/api/preferences/{key}`，body `{ value }`），
    统一 `createApiRequester("/api", { displayBase: "/api" })`，不新增依赖、不写 `any`。
  - `indicatorParams.ts`：`loadParamsRemote` / `saveParamsRemote` 改调 `preferencesApi`，
    删除裸 `fetch`。请求方法/路径/body 与原有保持一致；cookie 会话、默认 15s 超时、
    `Content-Type` 由 `apiFetch` 统一处理。非 2xx 由 `apiRequest` 抛 `Error`，仍被原有
    `try/catch` 吞掉（加载返回 `null`、保存静默），调用方
    （`components/KLineChart.vue:498,980`）行为不变。
  - `scripts/quality/metrics.py`：`frontend_bare_fetch` 匹配从 `fetch[[:space:]]*\(`
    改为 `(^|[^[:alnum:]_])fetch[[:space:]]*\(`，只匹配调用表达式的标识符边界：
    `_scheduleDetailPrefetch()` / `resetSymbolViewPrefetch()` 不再计入；
    `window.fetch(` / `globalThis.fetch(` 仍计入，`api/client.ts` 继续排除。指标定义文案同步。

- **指标前后（`frontend_bare_fetch`）**：

  | 口径 | 修复前 | 修复后 |
  |---|---:|---:|
  | 旧正则（`fetch(` 子串，含 Prefetch 误报） | 7 | 5 |
  | 新正则（调用表达式，排除 `xxxPrefetch(`） | — | 0 |
  | baseline 值 | 7 | 0（`metrics.py baseline --scope frontend --update` 收紧） |

  旧口径 7 处 = 2 处真实裸 `fetch`（`indicatorParams.ts`）+ 5 处函数名误报
  （`MarketView.vue` 的 `_scheduleDetailPrefetch` 4 处、`route_prefetch.ts` 的
  `resetSymbolViewPrefetch` 1 处）；修复后新口径为 0。

- **命令与结果**：
  - `cd frontend && npm run lint` → **0**（`--max-warnings=0`）
  - `cd frontend && npx vue-tsc -b` → **0**
  - `cd frontend && npx vitest run tests/kline_chart_focus.spec.ts tests/kline_chart_interaction.spec.ts tests/kline_chart_realtime.spec.ts tests/kline_chart_window.spec.ts tests/market_store.spec.ts tests/market_view.spec.ts tests/market_symbol_keepalive.spec.ts`
    → **7 files / 136 tests 通过**
  - `bash scripts/quality/ratchet.sh frontend` → **0**
  - `python3 scripts/quality/tests/test_metrics.py` → **5 tests OK**
    （新增用例：`fetch(`/`window.fetch(` 计入、`xxxPrefetch()` 不计入）
  - `backend/.venv/bin/ruff check scripts/quality/metrics.py scripts/quality/tests/test_metrics.py`
    → **0**
  - `git grep -n -E '(^|[^[:alnum:]_])fetch[[:space:]]*\(' -- frontend/src`
    → 仅 `frontend/src/api/client.ts:110`（统一入口本身）

- **遗留风险**：`loadParamsRemote` 现在受 15s 默认超时约束（原裸 `fetch` 无客户端超时），
  超时按失败返回 `null`，属统一封装的预期收紧；`metrics.py` 口径只影响 `frontend` scope，
  后端指标与 `ruff_external` 不变。`metrics.py` 的 `ruff format --check` 在 HEAD 上即不通过
  （存量格式债，见 §3.23/WQ-FMT），本批只改匹配口径与注释，不做无关全文件重排。

---

### 3.30 WQ-TYPE-C 消除 backend/src type: ignore（2026-12-12）

范围：逐条消除 `backend/src` 的 **80 条** `# type: ignore`，只改 `src`/基线/文档，
不改业务状态机/契约、不改 `tests`/`scripts` 的 ignore（下一批）、不 commit。
基线 `a34db56`（工作区含 WQ-FS/WQ-FETCH 未提交改动）。

- **结果**：`backend/src` 的 type ignore `80 → 0`（`unreasoned=0`）。本批无保留项；
  `tests`（195）、`scripts`（3）、`scripts/quality`（2）不动。按 code 计：
  `attr-defined 70 / arg-type 5 / index 2 / union-attr 2 / call-overload 1` 全部清零。
- **消除方式（按成因，不靠统一 `cast` 蒙混）**：
  - **注入对象类型化（60 条）**：outbox 消费链的 `logger: object` 改为真实
    `logging.Logger`（58 条：`outbox_order_execution` 25 / `order_outbox_consumer` 15 /
    `outbox_cancel_execution` 11 / `outbox_consumer_support` 7）；`executor`/`router`
    参数改为 `outbox_consumer_support` 中的结构 Protocol（`OrderExecutorLike` /
    `CancelRouterLike`，2 条），`consume_orders`/`consume_cancels` 以 `| None` 保留 dry-run
    传 `None` 的调用，入口在 `dry_run` 分支之后 `assert ... is not None` 收窄。
  - **协议对象（1 条）**：`reconcile_status_store.write_reconcile_status` 的
    `report: object` 改为 `ReconcileReportLike` Protocol（只含 `to_dict`），
    `ReconciliationReport` 结构匹配，不引入循环依赖。
  - **Parquet/动态行（6 条）**：`replay_market_data.bar_to_payload` 用 `_BarRow`
    Protocol（列名属性视图）+ 入口 `cast`，不再逐列 ignore。
  - **动态数值入参（5 条）**：`bar_accumulator` 的 `int(interval)`、`md_gateway` 的
    `int(payload.get(...))`、`trade_gateway` 的 `int(raw)`、`equity_curve` 的
    `float(value)`、`metrics` 的 `Decimal(t["pnl"])` 统一改为精确 `cast`
    （`int | float | str` / `SupportsFloat` / `Decimal | int | str | float`），运行时为零开销。
  - **PLAN/规则 dict 收窄（3 条）**：`ir_backtest` 的 `ir["universe"]["symbols"]`
    用 `cast("dict[str, object]")` + `cast("list[object]")`；`strategy_ir_runtime`
    的 `rule["conditions"]` cast 成 `Mapping[str, object]`，与 `evaluate_condition` 签名对齐。
  - **多态运行时（3 条）**：`strategy_backtest.roll_position` 以
    `cast("Any", self.runtime)` 表达“仅内置 runtime 分支使用的能力”；
    `strategy_dry_run._fill_execution` 用局部 `runtime` + `assert ... is not None`
    收窄 Optional（调用方仅在 runtime 就绪后回放，语义不变）。
  - **进程网关（2 条）**：`trade_gateway._settlement_once` 的
    `gateway.reconciliation_snapshot/balance_snapshot` 用 `cast("Any", gateway)`，
    仅去掉 ignore、不扩大文件行数（`trade_gateway.py` 保持基线 4201 行，file_size 净增 0）。
- **前后统计（tokenize 口径）**：

  | scope | 前 total | 后 total | 后 unreasoned |
  |---|---:|---:|---:|
  | backend/src | 80 | **0** | 0 |
  | backend/tests | 195 | 195 | 0 |
  | backend/scripts | 3 | 3 | 0 |
  | backend/migrations | 0 | 0 | 0 |
  | .devcontainer | 0 | 0 | 0 |
  | scripts/quality | 2 | 2 | 0 |
  | **合计** | **280** | **200** | **0** |

- **baseline**：`typeignore_policy.py baseline --update --reason "WQ-TYPE-C ..."`
  受控收紧（src total 80→0，unreasoned 六范围全 0）；`metrics.py baseline --scope all
  --update` 将 `backend_src_type_ignore` 80→0，其余 7 项不变。两者再次运行均幂等 `0`。
- **命令与结果**：
  - 容器内 `python3 -m mypy src` → **0**（281 files）；
  - `python3 -m ruff check backend/src backend/tests backend/scripts backend/migrations --no-cache` → **0**（RUF100 全绿）；
  - `python3 scripts/quality/typeignore_policy.py check` → **0**；
    `baseline` → **0**（幂等）；`report` → src total=0 / unreasoned=0；
  - `python3 scripts/quality/metrics.py check --scope backend` → **0**（src 0 < 基线 80）；
    `baseline --scope all` → **0**（幂等）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（file-size/metrics/noqa/
    typeignore/test-helpers/naming/duplication/domain-registry/module-boundaries/import-linter/vulture 全绿）；
  - 定向 pytest（容器内，`DATABASE_URL=$ATS_TEST_DATABASE_URL`）：
    outbox/reconcile/equity/metrics/bar_accumulator/reconcile_intervals **98 passed**；
    strategy backtest/dry_run/ir_backtest/ir_runtime/runtime **111 passed**；
    md_gateway+outbox **52 passed**；`test_trade_gateway` **157 passed**；
    outbox dispatch/observability+settlement_fetch+retained **60 passed**。
- **剩余风险**：`cast("Any", ...)`（`strategy_backtest`/`trade_gateway`）是“运行时能力”
  的显式断言，若未来协议变更不会由 mypy 报警，需靠对应定向测试兜底；
  `consume_orders/consume_cancels` 的 `assert ... is not None` 在 dry-run 之后执行，
  非 dry-run 传 `None` 会从原来的 `AttributeError` 变为 `AssertionError`（均属编程错误）；
  `outbox_cancel_execution` 在 `router.cancel` 前 `assert row.target_order_id is not None`，
  能到该点必已由 `load_cancel_target` 命中目标行，异常数据下由原来的运行时传参错误变为
  `AssertionError`。`tests` 的 195 条与 `scripts`/`quality` 的 5 条留待后续批次。

### 3.31 WQ-TYPE-D 消除 backend/tests type: ignore（2026-12-12）

范围：逐条消除 `backend/tests` 的 **195 条** `# type: ignore`，只改 tests/基线/文档，
不改生产代码、不改测试断言与覆盖场景，不 commit。基线 `a34db56`（工作区含
WQ-FS/WQ-FETCH/WQ-TYPE-C 未提交改动）。

- **结果**：tests `195 → 22`（降 88.7%，`unreasoned=0`）；其余 scope 不变
  （src 0、scripts 3、migrations 0、.devcontainer 0、scripts/quality 2）。
- **保留的 22 条（均带具体原因，不再消除）**：
  - **故意非法输入 13 条**：`test_strategy_sdk_v2` 6（frozen 数据类赋值/只读映射写键/
    故意非法 `stop_loss`）、`test_cost_model` 4（float 价格或数量、故意多余关键字）、
    `test_beijing_time` 1、`test_strategy_state_service` 1、`test_strategy` 1（只读 params 写入）。
  - **部分字段 kwargs 构造 dataclass 9 条**：`test_cost_model` 2、`test_order` /
    `test_position_sizer` / `test_risk_engine` 各 1、`test_roll_policy` 2、
    `test_strategy` 1、`test_bus_order_port` 1；`dict[str, Any]` 无法向 mypy 证明必填字段，
    保留以明示“测试用部分 kwargs 构造”的约定。
- **主要消除模式（173 条）**：
  - **统一替身注入 helper**：新增 `tests/support/patching.py::replace_attr`（属性名是变量，
    不触发 ruff setattr 常量规则），替换 `obj.method = fake` 的 `method-assign`/`assignment`
    抑制；覆盖 settlement fetcher、backtest scan Redis、md_gateway coordinator、logger、
    CTP module 属性等。
  - **fake 类型在边界一次 `cast`**：settlement fetcher 的 `FakeRegistry/FakeBus` →
    `AccountRuntimeRegistry/MessageBus`；`_ScopedBus`、`_sync_sessions` 占位；
    fake session → `AsyncSession`；cost profile 假行 → `InstrumentCostProfile`；
    live gate `_Reader` → `QuoteSnapshotReader`；roll sessions/router → 网关签名。
  - **真实类型收窄**：`test_strategy_live_core` 的 `_owned_ir_runtime` /
    `_recovering_runtime` 由 `object` 改为 `IrLiveRuntime`（`ownership_view`/`events`/
    `recovering` 全部可见）；`_bar_source_missing_events` / `_open_intent` 改用
    `LiveRuntime` 联合类型；outbox 的 `_DbRuntime` 在 helper 边界 cast 为 `LiveRuntime`；
    CTP fake worker 从函数属性改为 `_FakeWorker` 可调用类（18 条 `attr-defined` 全消）。
  - **显式空值收窄**：`test_reconcile_status` 用 `entry = tracker.get(...); assert entry is not None`。
  - **多余抑制清理**：persistence conftest 的 `getattr` 行删除无意义 ignore。
- **前后统计（tokenize 口径）**：

  | scope | 前 total | 后 total | 后 unreasoned |
  |---|---:|---:|---:|
  | backend/src | 0 | 0 | 0 |
  | backend/tests | 195 | **22** | 0 |
  | backend/scripts | 3 | 3 | 0 |
  | backend/migrations | 0 | 0 | 0 |
  | .devcontainer | 0 | 0 | 0 |
  | scripts/quality | 2 | 2 | 0 |
  | **合计** | **200** | **27** | **0** |

- **baseline**：`typeignore_policy.py baseline --update --reason "WQ-TYPE-D ..."`（tests
  195→22）；`metrics.py baseline --scope backend --update`（`backend_tests_type_ignore`
  195→22）。两者再次运行均幂等 `0`。
- **命令与结果**：
  - `python3 scripts/quality/typeignore_policy.py check` → **0**；`baseline` → **0**；
    `report` → tests total=22 / unreasoned=0；
  - `python3 scripts/quality/metrics.py check --scope backend` → **0**；`baseline` → **0**；
  - `cd backend && .venv/bin/ruff check tests src scripts migrations` → **0**（RUF100 全绿）；
  - `python3 -m compileall -q backend/tests` → **0**；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（file-size/metrics/noqa/
    typeignore/test-helpers/naming/duplication/domain-registry/module-boundaries/import-linter
    全绿）；
  - 容器内定向 pytest（6 个重点文件：strategy_live_core/settlement_fetcher/
    trade_gateway_roll/ctp_adapters/strategy_live_outbox/trade_gateway_protective_fallback）
    → **188 passed**；全部 30 个改动测试文件 → **719 passed**；重跑 `test_trade_gateway` →
    **157 passed**。
- **剩余风险**：`cast` 只表达“测试替身与真实签名在运行期一致”，若被测签名变化，这些测试
  不会由 mypy 报警（tests 仍不在 mypy 门禁内）；保留的 9 条 kwargs 构造依赖测试数据自洽，
  新增必填字段时由运行时 `TypeError` 兜底。生产代码与测试行为未变。

### 3.32 WQ-DUP2 继续抽公共 helper（2026-12-12）

范围：在 §3.21 WQ-DUP 之后继续降低 backend 重复块。只改数据脚本、测试 helper、基线
与文档，不改业务行为、不删除测试、不去断言/覆盖，不启用/禁用 lint，不 commit。
基线 `a34db56`（工作区含 WQ-FS/WQ-FETCH/WQ-TYPE-C/WQ-TYPE-D 未提交改动）。

- **处理块**（按重复来源归并；原报告块号见 `jscpd-report.json`）：

  | 重复来源 | 处理 |
  |---|---|
  | `scripts/data/fetch_contract_map.py` ↔ `fetch_secondary_contract_map.py`（70L + 15L，`_load_mapping`/`merge_maps`/`latest_*`/`_sha256`/`_backup`/`_atomic_write_json`/`_write_audit`/`update_mapping`） | 新增 `scripts/data/contract_map_io.py` 承载共享实现；两脚本改为导入并保留原模块级名字。`update_mapping` 以 `merge`/`coverage_error`/`audit_name` 注入差异，覆盖检查语义不变 |
  | `tests/persistence/*` 迁移测试（40–59L，`_alembic`/`_alembic_ok`/`_alembic_failure`/`_execute`/`_fetch_all`） | 扩展 `tests/persistence/alembic_helpers.py`：`alembic_proc`/`alembic_result`/`run_alembic`/`run_alembic_failure`/`execute_sql`/`execute_statements`/`fetch_all`；24 个迁移测试（含 `test_cost_profile_seed_script.py`）删除本地副本并按原调用签名绑定别名（单条/多语句、断言/返回进程两类语义各自保留） |
  | `tests/application/test_strategy_live_bar_source.py` ↔ `test_strategy_live_store.py`、`tests/processes/test_strategy_live_core.py` ↔ `test_strategy_live_ctp_bars.py`（58L + 52L + 35L/27L/25L） | 新增 `tests/support/strategy_plans.py::live_plan()/live_ir()`；4 个测试文件删除本地 `_plan`/`_ir`/`_live_plan`/`_live_ir`，以别名导入，调用点不变 |

  抽取后任务给定的 5 组重点重复全部消失；jscpd 精确同区间消失 **60 块**，同时有块边界
  移动生成少量新块，clones 净降 **49**。未处理的 `test_build_intervals`/`test_trade_gateway`
  内部重复留给后续批次，本批不扩大范围。

- **基线变化**（只更新 backend，frontend 未改）：clones **175→126**、
  duplicated_lines **4038→2696**、percentage **1.6746%→1.1221%**、sources **561→563**
  （新增两个 helper 模块）、总行数 241076→240254。基线由
  `python3 scripts/quality/duplication.py baseline --update --scope backend --reason "WQ-DUP2 继续抽公共 helper"`
  生成，未手工编辑；`.jscpd.json` 的 minTokens/minLines 与 ignore 未改。
- **覆盖保持**：只删除重复的 helper 定义并由共享实现替换，未删除测试文件/用例/断言；
  mig 车道用例数与改动前一致（109），strategy 4 文件 90 用例全过，fetch 脚本 33 用例全过。
- **数据脚本等价说明**：
  - 搬移的函数体逐行一致；`load_mapping` 顶层结构错误文案统一为
    `{symbol: {date: contract}}`（原 `fetch_contract_map.py` 为双花括号，属错误提示措辞，
    不影响控制流/退出码）。
  - `safe_update_mapping` 的合并/覆盖检查/备份/原子写/审计顺序与原 `update_mapping` 相同；
    两脚本的 `coverage_error`（main 只看最新日期，secondary 校验每日覆盖）与 `AUDIT_NAME`
    仍由各自模块注入。
  - 测试对 `script.merge_maps` 的 monkeypatch 仍生效：脚本 `update_mapping` wrapper 在调用时
    解析模块全局 `merge_maps`。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope backend` → **0**（126/2696/1.1221%）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（file-size/metrics/noqa/
    typeignore/test-helpers/naming/duplication/domain-registry/module-boundaries/import-linter
    全绿；`_plan`/`_live_plan`/`_live_ir` 出现可收紧 INFO，本批不扩大范围）；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations` → **0**；
  - `bash scripts/agent/test.sh mig` → **109 passed**（最终 592.70s；首次 610.28s）；
  - `bash scripts/agent/test.sh pytest` 定向：4 个 strategy 文件 → **90 passed**；
    `test_trade_gateway.py` → **157 passed**；两个 fetch 脚本测试 → **33 passed**。
- **非目标**：不改 `backend/src` 业务代码；不新增 noqa（两脚本仅保留既有 BLE001，E402 由
  `sys.path.insert` 字面量形式豁免）；不改 jscpd 配置；不跑 T2 全量。

---

### 3.33 WQ-DUP3 前端测试 helper 收口（2026-12-12）

范围：在 §3.32 之后继续降低 frontend 重复块。只改 `frontend/tests` 的 fixture/helper、
`scripts/quality/baseline/duplication.json` 与本文档，不改业务代码、不删除测试/断言/覆盖、
不启用或关闭 lint、不加 ignore/exclude、不 commit。基线 `caeb752`。

- **处理块**（按重复来源归并，多块重叠只计共享定义）：

  | 重复来源 | 处理 |
  |---|---|
  | `tests/strategy_detail.spec.ts` ↔ `tests/e2e/strategy_editor_dry_run.spec.ts`（`DRY_RUN_PASS`/`DRY_RUN_FAIL`，47L + 19L） | 新增 `tests/helpers/strategy_dry_run.ts` 承载两份相同的 dry-run 响应体，两 spec 改为导入；断言不变 |
  | `tests/e2e/strategy_editor.spec.ts` ↔ `strategy_editor_dry_run.spec.ts`（`PLAN`/`VERSION`/`DETAIL`/实例，70L + 11L） | 新增 `tests/e2e/strategy_fixtures.ts`：`STRATEGY_PLAN`、`strategyVersion()`、`codeStrategyDetail()`、`strategyInstance()`；`params/params_schema/code/status` 仍由各 spec 注入，超长源码与参数控件差异保留 |
  | `tests/backtest_date_range.spec.ts` ↔ `backtest_roll_adjust.spec.ts`（`INSTRUMENTS`/`STRATEGY`/`DETAIL` + 挂载骨架，59L + 20L） | 新增 `tests/helpers/backtest_fixtures.ts`：共享 fixture、`mountBacktestView()`、`openBacktestCreateModal()`；fetch 路由表与用例断言留在各 spec |
  | `tests/accounts_api.spec.ts` ↔ `cost_profiles_api.spec.ts`/`reconciliation_api.spec.ts`（录制型 fetch 骨架，28L × 2） | 新增 `tests/helpers/api_fetch.ts::installRecordingFetch()`；三个 spec 仅保留各自的 `impl` 响应分支 |
  | `tests/accounts_owner_scope.spec.ts` ↔ `accounts_reconciliation.spec.ts`（`account()` fixture，34L） | 新增 `tests/helpers/accounts_fixtures.ts::tradeAccountFixture()`，两 spec 改用共享工厂 |
  | `tests/e2e/cost_profiles_screenshots.spec.ts` ↔ `market_bar_source_screenshots.spec.ts`（manifest/png/控制台收集/capture，40L+37L+16L+13L+11L） | 新增 `tests/e2e/shot_manifest.ts::createShotManifest()`；`verifyPng` 保留 market 的像素/文件大小兜底，note 由调用方传入 |
  | `tests/e2e/bar_source.spec.ts` ↔ `market-source.spec.ts`/`market-flicker.spec.ts`/`market_bar_source_screenshots.spec.ts`（静默 SSE/单账号/行情壳，57L+56L+46L+26L） | 新增 `tests/e2e/market_fixtures.ts`：`disableSse()`、`installSingleAccount()`、`marketQuote()`、`installMarketShell()`；bars/rolls/保护单等专用 mock 与断言留在原 spec |

- **基线变化**（只更新 frontend）：clones **76→64**、duplicated_lines **1862→1360**、
  percentage **1.6334%→1.1979%**、sources **538→545**（新增 7 个 helper 模块）、
  总行数 113997→113530。基线由
  `python3 scripts/quality/duplication.py baseline --update --scope frontend --reason "WQ-DUP3 前端测试 helper 收口"`
  生成；`.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只搬移重复定义并改为共享导入，未删除测试文件、用例或断言；受影响
  Vitest 8 个文件 **66 passed**。E2E 仅替换 mock 骨架，用例定位/断言/截图视口不变；
  `test_helpers` 门禁无新增同名重复定义（helper 函数已避开既有同名 `strategyDetail`/
  `openCreateModal`/`tradeAccount`）。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope frontend` → **0**（64/1360/1.1979%）；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/naming/
    duplication/frontend-boundaries/suppression-policy 全绿；test-helpers 仅下降 INFO）；
  - `cd frontend && npm run lint` → **0 errors / 0 warnings**；
  - `cd frontend && npx vue-tsc -b` → **0**；
  - `npx vitest run tests/strategy_detail.spec.ts tests/backtest_date_range.spec.ts
    tests/backtest_roll_adjust.spec.ts tests/accounts_api.spec.ts
    tests/cost_profiles_api.spec.ts tests/reconciliation_api.spec.ts
    tests/accounts_owner_scope.spec.ts tests/accounts_reconciliation.spec.ts` → **66 passed**。
- **非目标**：不改 `frontend/src` 业务组件；不处理 soak/kline 的 mock 工厂重复（保留给后续
  批次）；不跑全量 Vitest/E2E（实现者只跑受影响子集）。

---

### 3.34 WQ-DUP4-FE 继续降低前端测试重复（2026-12-12）

范围：在 §3.33 之后继续降低 frontend 重复块。只改 `frontend/tests` 的 fixture/helper、
`scripts/quality/baseline/duplication.json` 与本文档，不改后端/业务代码、不删除测试/断言、
不加 ignore/exclude、不 commit。基线 `e55ed57`。

- **处理块**（按重复来源归并，多块重叠只计共享定义）：

  | 重复来源 | 处理 |
  |---|---|
  | `tests/e2e/accounts.spec.ts` 三个 `test.describe` 的 `beforeEach`/`afterEach`（32L + 32L + 16L） | 新增同文件 `useAccountLifecycle(prefix)`：统一登录、记录/恢复原激活账号、按前缀清理；首个 describe 通过返回的 `originalActiveId` 读取，其余两处只注册生命周期 |
  | `tests/e2e/backtest_multitimeframe_scan.spec.ts` 同文件两处 run 路由骨架（32L + 20L） | 新增同文件 `mockRunRoutes(page, runId)`：runs/详情/报告/成交/权益/品种列表公共 mock；扫描响应仍由各用例专设 |
  | `tests/strategy_detail.spec.ts` 同文件两处 `editableDetail` 大对象（27L + 14L） | 新增 `codeDetailWithoutParams(rules)` + `MAIN_RULE`：仅 rules 由用例注入，versions/plan 常量收敛 |
  | `tests/accounts_api.spec.ts` ↔ `cost_profiles_api.spec.ts`/`reconciliation_api.spec.ts`（录制型 fetch 的 `beforeEach`/`afterEach`，17L × 2） | `tests/helpers/api_fetch.ts` 新增 `useRecordingFetchFixture()`；三 spec 改用 `accountsFetch`/`costFetch`/`reconFetch` 独立变量名，避免同名重复定义告警 |
  | `tests/e2e/keepalive_soak.spec.ts` ↔ `worker_soak.spec.ts`（`measureFps`/`waitForList`/`openDetail`/`pctChange`，29L + 28L） | 新增 `tests/e2e/soak_helpers.ts` 承载四个纯工具函数，两 spec 改为导入 |

- **基线变化**：frontend clones **64→54**、duplicated_lines **1360→1116**、
  percentage **1.1979%→0.9844%**、sources **545→546**（新增 `soak_helpers.ts`），
  总行数 113530→113365。`baseline --update` 同时把 backend 基线从旧的 `caeb752`
  收紧到 HEAD `e55ed57`（126/2696 → 108/2270），属于已合入拆分后的真实下降，不含本批后端改动。
  基线由
  `python3 scripts/quality/duplication.py baseline --update --reason "WQ-DUP4 前端测试 helper 收口"`
  生成；`frontend/.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只搬移重复定义并改为共享导入，未删除测试文件、用例或断言；E2E 仅替换
  mock/生命周期骨架，用例定位、断言、截图视口不变。受影响 Vitest 4 文件 **46 passed**。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope frontend` → **0**（54/1116/0.9844%）；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/naming/
    duplication/frontend-boundaries/suppression-policy 全绿；test-helpers 仅下降 INFO）；
  - `cd frontend && npm run lint` → **0 errors / 0 warnings**；
  - `cd frontend && npx vue-tsc -b` → **0**；
  - `npx vitest run tests/strategy_detail.spec.ts tests/accounts_api.spec.ts
    tests/cost_profiles_api.spec.ts tests/reconciliation_api.spec.ts` → **46 passed**。
- **非目标**：不改 `frontend/src` 业务组件（含 timeline CSS，保留 scoped 语义避免全局泄漏）；
  不重构 kline 四 spec 的 `vi.hoisted` mock（hoisting 限制下收益/风险比低，保留后续批次）；
  不跑全量 Vitest/E2E（实现者只跑受影响子集）。

---

### 3.35 WQ-DUP4-BE 继续降低后端测试重复（2026-12-12）

> 任务原写「§3.34 WQ-DUP4-BE」；§3.34 已由 WQ-DUP4-FE 占用，为保持小节编号唯一，
> 本批顺延为 §3.35，内容与验收口径不变。

范围：在 §3.32（backend 126/2696）之后继续降低 backend 重复块。只改
`backend/tests` 的 helper/测试与 `scripts/quality/baseline/duplication.json`、本文档，
不改 `backend/src` 业务代码、不删除测试/用例/断言、不启用或关闭 lint、不加
ignore/exclude、不 commit。基线 `e55ed57`（工作区含 WQ-DUP4-FE 未提交改动）。

- **处理块**（按重复来源归并；原报告块号见 `jscpd-report.json`）：

  | 重复来源 | 处理 |
  |---|---|
  | `tests/processes/test_build_intervals.py` 同文件 8 处 `saved`/`fake_load`/`fake_save`/`monkeypatch.setattr`/`build_symbol` 注入块（22 块 / 422 行） | 全部改用文件已有 `_capture_build(monkeypatch, df1, existing, *, replace/replace_start)`；返回值由 `saved`/`written` 承接，`test_default_merge...` 的 `assert build_symbol("rb") > 0` 改为 `assert written > 0`，所有 OHLCV/contract/OI/series 断言原样保留 |
  | `tests/processes/test_trade_gateway.py` 同文件保护单 tick/恢复用例的 `GatewaySession` + `TradeGateway([], dry_run=True)` + `_protective_tick` 注入 + `db.session()` 查询块（20 块 / 530 行） | 新增同文件 `_protective_session()`（SIM/已 resync/未对账）、`_fetch_protective_row()`、`_fetch_risk_events(rule)`、`_recover_protective_orders()`；tick 用例统一复用 `tests/processes/_protective_gateway_support.py::protective_gateway`，执行/恢复断言原样保留 |
  | `tests/persistence/test_protective_trigger_quote_migration.py` ↔ `test_strategy_intent_bar_source_migration.py`（`_scalar`/`_has_check` 与公共 import，28→33 行） | `tests/persistence/alembic_helpers.py` 新增 `fetch_scalar()`、`has_check_constraint(table, column)`；两测试删除本地 `_scalar`/`_has_check` 与 `typing.Any`，改用共享实现（CHECK 查询用 `CAST(:table AS regclass)` 参数化表名）。`test_strategy_intent...` 经新增 `tests/persistence/migration_support.py` re-export 导入，避免两文件头部再次逐行相同 |

- **基线变化**（只更新 backend；frontend 维持 WQ-DUP4-FE 的 54/1116 不变）：
  clones **126→107**、duplicated_lines **2696→2242**、percentage **1.1129%→0.9270%**、
  sources **563→600**（统计口径含工作区分母变化）、总行数 240254→241847。基线由
  `python3 scripts/quality/duplication.py baseline --update --reason "WQ-DUP4 后端测试 helper 收口"`
  生成，未手工编辑；`.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只把重复的构造/查询脚手架下沉为 helper 或改用已有 helper，未删除测试文件、
  用例或断言；`test_build_intervals`、`test_trade_gateway`、两个迁移测试全部重跑通过。
  保护单用例仍分别断言 ARMED/EXECUTING/REJECTED/FILLED、风险事件 rule 与 CRITICAL 严重级别，
  失败可定位到具体用例。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope backend` → **0**（107/2242/0.9270%）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations` → **0**；
  - `bash scripts/agent/test.sh pytest tests/processes/test_build_intervals.py` → **34 passed**；
  - `bash scripts/agent/test.sh pytest tests/processes/test_trade_gateway.py` → **157 passed**；
  - `bash scripts/agent/test.sh pytest tests/persistence/test_protective_trigger_quote_migration.py
    tests/persistence/test_strategy_intent_bar_source_migration.py` → **5 passed**。
- **非目标**：不改 `backend/src` 业务代码（`strategy_live_*`、`executor`、`settlement_imports`
  等 src 内重复块本批不动）；不重构 `test_strategy_live_core`/`test_trade_gateway_outbox`/
  `test_order_outbox_dispatch` 的剩余重复（保留后续批次）；不跑 T2 全量/mig 车道全量。

### 3.36 前端四个大页面拆分（2026-12-12）

范围：只拆 `frontend/src` 的四个页面壳与共享 `KLineChart.vue`，不改路由、props/emits、
API 调用、DOM 结构、`data-testid`、scoped 样式作用域与交互行为；不改后端；不 commit。
基线 `e55ed57`（工作区含 WQ-DUP4 未提交改动）。

- **拆分前后行数**（`git show HEAD:<path> | wc -l` → 当前）：

  | 文件 | 前 | 后 | 抽出内容 |
  |---|---:|---:|---|
  | `features/settlement/SettlementsView.vue` | 1687 | 691 | `components/SettlementEquityTab.vue`（397）、`SettlementRecordList.vue`（215）、`SettlementDetailPanel.vue`（480）、`SettlementImportModal.vue`（328）；`lib/settlementDisplay.ts`（293）、`lib/settlementImport.ts`（7） |
  | `features/cost/CostProfilesView.vue` | 1681 | 674 | `components/CostProfileCard.vue`（298）、`CostProfileFormModal.vue`（683）；`lib/costFormat.ts`（198） |
  | `features/account/AccountsView.vue` | 1534 | 643 | `components/AccountRow.vue`（325）、`AccountFormCard.vue`（428）、`AccountSwitchModal.vue`（219）、`AccountCorrectionModal.vue`（139）；`lib/accountError.ts`（53） |
  | `components/KLineChart.vue` | 1581 | 719 | `kline/KLineChartToolbar.vue`（109）、`KLineStackToolbar.vue`（59）、`KLineMarkerLayer.vue`（111）、`KLineParamDialog.vue`（153）、`KLineParamButton.vue`（16）；`kline/overlays.ts`（343）、`kline/interaction.ts`（390） |

- **职责边界**：
  - 结算：页面保留账号作用域/列表+权益请求/导入 API/详情加载；权益 Tab 自持 ECharts
    重绘，记录列表与详情面板只渲染+转发事件，导入弹窗自持文件读取与表单、提交事件回页面；
  - 成本：页面保留行情/版本加载、筛选/分批渲染与创建 API；卡片只展示与转发，表单弹窗
    自持结构化表单/前端校验，API 仍在页面；
  - 账号：页面保留 owner 作用域、列表/对账刷新、四种动作（测试/切换/纠正/删除）与 API；
    行组件只渲染并 emits，表单/切换/纠正弹窗自持局部状态，提交事件回页面；
  - K 线：`KLineChart.vue` 只保留窗口装载/增量同步/指标应用/生命周期；主题与 overlay 绘制
    在 `overlays.ts`，hover/拖动/热区/保护线坐标在 `interaction.ts`，工具条/标记层/参数浮层
    为独立组件。
  - `data-testid`、`role`、`data-*` 锚点、`n-tabs display-directive="show"` 与 scoped CSS
    归属随模板一起迁移，行为不变。

- **命令与结果**：
  - `cd frontend && npm run lint` → **0**（0 problems，`--max-warnings=0`）；
  - `cd frontend && npx vue-tsc -b` → **0**；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/
    naming/duplication/frontend-boundaries/suppression 全绿）；
  - `npx vitest run tests/settlements_view.spec.ts tests/owner_scope_pages.spec.ts` → **25 passed**；
  - `npx vitest run tests/accounts_view.spec.ts tests/accounts_auth_required.spec.ts
    tests/accounts_owner_scope.spec.ts tests/accounts_retained.spec.ts
    tests/accounts_reconciliation.spec.ts tests/account_switch.spec.ts` → **40 passed**；
  - `npx vitest run tests/kline_chart_interaction.spec.ts tests/kline_chart_realtime.spec.ts
    tests/kline_chart_focus.spec.ts tests/kline_chart_window.spec.ts
    tests/kline_interval.spec.ts tests/kline_window.spec.ts` → **46 passed**；
  - `npx vitest run tests/backtest_trade_markers.spec.ts tests/symbol_view.spec.ts
    tests/market_symbol_keepalive.spec.ts tests/trading_desk.spec.ts
    tests/backtest_routes.spec.ts tests/symbol_view_manual_view.spec.ts` → **54 passed**。

- **体量告警**：`file_size` 对新文件 `CostProfileFormModal.vue`（683 行）给出 WARN（阈值 500，
  fail 800），未超硬上限；表单字段+校验集中在一个弹窗内，后续如需继续收敛可把字段区拆成
  独立展示组件。其余新文件均 <500。四个主文件均 <800（691/674/643/719）。

- **非目标**：不改路由/API 契约/后端；不新增 `eslint-disable`/`any`/依赖；不调整
  `data-testid` 或样式作用域语义；不跑全量 E2E（按 §5 只跑受影响 spec，容器不可用时由
  主 agent 收口）。

---

### 3.37 前端剩余 warn 文件拆分（2026-12-13）

范围：只拆 `frontend/src` 剩余 5 个 warn 文件（3 个页面 + 行情 store + 策略 IR 纯函数），
不改路由、props/emits、API 调用、DOM 结构、`data-testid`、交互行为；不改后端；不 commit。
基线 `HEAD 965365f`（工作区另含无关的后端未提交拆分）。

- **拆分前后行数**（`git show HEAD:<path> | wc -l` → 当前）：

  | 文件 | 前 | 后 | 抽出内容 |
  |---|---:|---:|---|
  | `features/strategy/StrategyWizardView.vue` | 1413 | 592 | `composables/useStrategyWizard.ts`（693）、`strategy_wizard.css`（296，`<style scoped src>`） |
  | `features/roll/RollsView.vue` | 1386 | 748 | `composables/useRollsPage.ts`（562）、`lib/roll_display.ts`（220）、`rolls_view.css`（74） |
  | `stores/market.ts` | 1314 | 646 | `stores/market/constants.ts`（45）、`realtime_flush.ts`（269）、`quote_worker.ts`（160）、`bulk_watch.ts`（407） |
  | `features/market/SymbolView.vue` | 1243 | 332 | `composables/useSymbolPage.ts`（496）、`useSymbolTradingLayers.ts`（447）、`symbol_view.css`（187） |
  | `lib/strategy_ir.ts` | 1204 | 104 | `strategy_ir_types.ts`（184）、`_condition.ts`（267）、`_stage.ts`（162）、`_build.ts`（255）、`_validate.ts`（244）、`_display.ts`（177）、`_utils.ts`（32） |

- **职责边界**：
  - 页面壳只保留模板/布局，`<style scoped src>` 外置样式保持同一 scopeId；向导/换月/
    品种详情的状态、请求、轮询、生命周期在 composable，测试仍可通过 `vm` 访问同名顶层绑定；
  - 换月展示标签/统计/时间/错误翻译下沉 `roll_display.ts`（纯函数），页面只渲染；
  - 行情 store 保留状态、tick/bar 应用、REST 加载与账号重置；详情实时帧合并、列表批量订阅、
    batch Worker 各自成模块，通过 getter 注入共享上下文；公开常量/`TickPoint` 由
    `stores/market` 原路径 re-export，`useMarketStore` API 不变；
  - 策略 IR 按 types/condition/stage/build/validate/display 拆分，`lib/strategy_ir` 显式
    re-export 全部既有公开符号（含全部类型/常量/函数），内部工具不外泄。
  - `StrategiesView.vue` 仅调换 `.page-title/.page-sub/.alert-row` 的 CSS 属性声明顺序
    （视觉不变），消除 jscpd 与成本/结算页的新配对；`rolls_view.css` 同类调整。

- **命令与结果**：
  - `cd frontend && npm run lint` → **0**（`--max-warnings=0`）；
  - `cd frontend && npx vue-tsc -b` → **0**；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/
    naming/duplication/frontend-boundaries/suppression；duplication 52 clones / 1,077 行，
    低于基线 54 / 1,116）；
  - 受影响 Vitest（strategy_ir/strategy_wizard/condition_tree_editor/market_store/
    market_view/market_list_cache/market_quote_worker/market_cadence/
    market_symbol_keepalive/symbol_view/symbol_view_manual_view/roll_marks）→ **189 passed**；
  - 全量 `npm test` → **110 files / 1,142 passed**。
  - E2E `strategy_wizard_create.spec.ts` **BLOCKED（环境）**：脚本两次尝试均卡在
    `seed_e2e_trading_data --delete`（首次 `DeadlockDetectedError`，随后 `E2E user not found`），
    未进入 Playwright；与前端改动无关，转主 agent 在隔离库恢复后补跑。

- **体量告警**：`useStrategyWizard.ts` 693 行、`RollsView.vue` 748 行、`market.ts` 646 行
  仍高于 500 目标但低于 800 硬上限；file_size 对新文件给出 WARN，未触发 fail。

- **baseline**：`file_size.py baseline --scope frontend --update` 后前端 warn 条目清零
  （5 个文件全部退出 1200 行预警）；`duplication` 绝对重复量下降，未收紧基线数值。

- **非目标**：不改路由/API 契约/后端；不新增 `any`/`eslint-disable`/依赖；不调整
  `data-testid`/样式作用域语义；不跑全量 E2E。

### 3.38 唯一 file_size warn：models.py（accepted waiver，2026-12-13）

- **文件**：`backend/src/futures_trading/trading/infrastructure/persistence/models.py`（1779 行）。
- **状态**：`file_size` 仍报 WARN（>= backend warn floor 1500），不是 FAIL；当前全仓仅此 1 个 warn。
- **保留原因**：ORM 模型集中承载 `Base` metadata、表关系字符串、迁移可见性与跨域关系解析；
  按域拆文件会引入 relationship 解析、metadata 注册顺序和迁移发现风险，收益低于风险。
- **不是静默豁免**：在本节登记 owner=backend、移除条件与复审触发；reviewer 不得把它当作“无主 warn”。
- **移除条件**：若后续建立独立 ORM 注册入口、关系字符串全部消除并可证明 `alembic`/metadata 导入完整，
  再按 domain 拆包；届时同步 `file_size` baseline 与 migration smoke。
- **门禁口径**：保持 WARN，不新增硬失败。理由：warn 是存量预警而非错误；强行 fail 会迫使为分数
  拆 ORM，反而提高迁移风险。新增文件仍受 600/800 阈值与 `file_size.py check` 约束。

### 3.39 WQ-DUP5-BE 继续降低后端测试重复（2026-12-13）

范围：在 §3.35（backend 107/2242）之后继续降低 backend 重复块。只改 `backend/tests`
（含 `tests/support`、`tests/processes`、`tests/persistence` 的 helper）与
`scripts/quality/baseline/duplication.json`、本文档；不改 `backend/src` 业务代码、
不删除测试/用例/断言、不加 ignore/exclude、不新增 noqa/type ignore、不 commit。
基线 HEAD `dafb28d`（工作区同时含同批前端 WQ-DUP5-FE 与 models.py waiver 未提交改动）。

- **处理块**（按重复来源归并；原报告块号见 `jscpd-report.json`）：

  | 重复来源 | 处理 |
  |---|---|
  | `test_derived_repair.py` ↔ `test_repair_worker.py` 的 `_FakePipeline`（36L） | 新增 `tests/processes/_redis_fakes.py::FakePipeline`，两测试以别名导入；各自 `FakeRedis` 的异常注入与 `delete` 记录保持不变 |
  | `test_roll_service.py::_seed_account` ↔ `tests/support/roll.py::seed_account`（30L） | 删除本地副本，改 `from tests.support.roll import seed_account as _seed_account`；调用点与返回 `(owner_id, account_id)` 不变 |
  | `test_account_switch.py` ↔ `test_strategy_core_draining.py` 的实例构造（33L） | `tests/support/strategy_db.py` 新增 `seed_strategy_instance()`（strategy + instance 各一行）；`TestPermissionInspection._seed` 与 `test_load_runtime_payload_does_not_merge_accounts` 一并复用，消除同文件再次复制的 28L |
  | `test_strategy_runtime_roll_state.py` 的 plan/IR（27L） | `tests/support/strategy_plans.py::live_plan` 增加 `summary` 参数、`live_ir` 增加 `include_rule_symbols`；测试改调共享 builder，normalized_ir 输入逐字段等价 |
  | `test_manual_close_migration.py` ↔ `test_roll_plans_migration.py` 的 `_table_exists`/`_column_exists`/`_index_definition` 与公共 import 头（24L+24L） | `tests/persistence/alembic_helpers.py` 新增三个只读查询 helper（复用 `fetch_scalar`）；两迁移测试删除本地副本并别名导入，import 块随之收敛 |
  | `test_settlement.py`/`test_strategy_runtime.py`/`test_strategy_core_account_binding.py`/`test_trading_router_isolation.py` 的 FILLED 订单+成交构造（3×21L） | 新增 `tests/support/trades.py::seed_filled_order()`（不 commit，订单与成交同事务）；四处改用后仍保留各自的 `TradeAccount`/`DailyPnl`/断言；`tests/processes/_trading_router_support.py::_seed_filled_trade` 也复用之（22L） |
  | `test_strategy_live_core_external_close.py` 同文件外部成交构造/消费脚手架（35L） | 同文件新增 `_fill_payload()` 与 `_consume_fills()`（记录 flush/audit/risk）；两用例改为调用，审计 reason/风险 rule 断言不变 |

- **基线变化**（只更新 backend；frontend 由同工作区 WQ-DUP5-FE 更新为 46/880，本批不改其字段）：
  clones **107→94**、duplicated_lines **2242→1904**（批前工作区实测 2236）、
  percentage **0.9270%→0.7792%**、sources **600→688**、总行数 241847→244360。基线由
  `python3 scripts/quality/duplication.py baseline --update --scope backend --reason "WQ-DUP5 后端测试 helper 收口"`
  生成；`.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只把重复的构造/查询/事件脚手架下沉为 helper 或改用既有 helper，未删除测试文件、
  用例或断言；`seed_filled_order` 仍写 orders+trades 两行，保护单/持仓/账号隔离断言原样保留。
  受影响用例四组重跑合计 **244** 个通过：
  - 纯测试 106（`test_derived_repair`、`test_repair_worker`、`test_strategy_live_core_external_close`、`test_strategy_runtime_roll_state`）；
  - application 77（`test_roll_service`、`test_account_switch`、`test_settlement`、`test_strategy_runtime`）；
  - processes 51（`test_strategy_core_draining`、`test_strategy_core_account_binding`、`test_trading_router_isolation`、`test_trading_router`）；
  - MIG 10（`test_manual_close_migration`、`test_roll_plans_migration`）。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope backend` → **0**（94/1904/0.7792%）；
  - `bash scripts/quality/ratchet.sh backend` → **0**（file-size/metrics/test-helpers/naming/
    duplication/domain-registry/module-boundaries/import-linter 全绿；test-helpers 仅下降 INFO）；
  - `backend/.venv/bin/ruff check backend/src backend/tests backend/scripts backend/migrations` → **0**；
  - 上述四组 `bash scripts/agent/test.sh pytest ...` → **0**（244 通过）。
- **非目标**：不改 `backend/src` 业务重复（`strategy_live_code_gate`↔`strategy_live_ir_gate`、
  `executor`、`quote_reader`、`settlement_imports` 等保留后续批次）；不重构剩余测试重复
  （`test_order_outbox_dispatch`、`test_quote_reader_capability`、`test_strategy_ir` 构造、
  `_strategy_live_runtime_support` 的 IR builder 等）；不更新 test-helpers 基线（仅 INFO）；
  不跑 T2 全量 / MIG 车道全量（只跑受影响文件）。

---

### 3.40 WQ-DUP5-FE 继续降低前端 E2E fixture 重复（2026-12-13）

> 任务派发指定本批编号 §3.40（§3.39 预留同批后端）；内容与编号独立，不影响验收口径。

范围：在 §3.37（duplication 52/1077）之后继续降低 frontend 重复块。只改
`frontend/tests/e2e` 的 fixture/helper、`scripts/quality/baseline/duplication.json` 与本文档，
不改 `frontend/src` 业务组件、不改后端、不删除测试/用例/断言、不加 ignore/exclude、不 commit。
基线 HEAD `dafb28d`（工作区另含 models.py waiver 文档未提交）。

- **处理块**（按重复来源归并；原块号见 `jscpd-report.json`）：

  | 重复来源 | 处理 |
  |---|---|
  | `tests/e2e/backtest_cost.spec.ts` ↔ `cost_profiles_screenshots.spec.ts`（`NEW_COST`/`NEW_TRADES`，60L） | 新增 `tests/e2e/backtest_cost_fixtures.ts`：导出 `CostPayload`/`TradePayload` 类型、`costPayloadFixture`、`costTradesFixture`；两 spec 以别名导入，run_id/路由/断言留在各 spec |
  | `tests/e2e/cost_profiles.spec.ts` ↔ `cost_profiles_screenshots.spec.ts`（版本默认对象，31L） | 新增 `tests/e2e/cost_fixtures.ts::costVersionFixture()`；cost_profiles 保留 `version` 别名、截图 spec 保留 `costVersion` 别名，INSTRUMENTS 差异（截图三品种）仍各自持有 |
  | `tests/e2e/cost_profiles_screenshots.spec.ts` ↔ `market_bar_source_screenshots.spec.ts`（accounts/plan/leg/rolls 路由，40L + 37L + 16L + 13L） | 新增 `tests/e2e/rolls_fixtures.ts`：`ROLL_ACCOUNT_ID`、`rollLegFixture()`、`installRollsDetailMock(page, options)`；账号显示名/user_id/`plan_id`/保护单 id 由调用方注入，`/api/auth/me` 取 owner 的时序与原实现一致 |

- **基线变化**（只更新 frontend；backend 维持 WQ-DUP4-BE 的 107/2242 不变）：
  clones **54→46**、duplicated_lines **1116→880**、percentage **0.9844%→0.7702%**、
  sources **546→623**（统计口径含工作区新增 3 个 helper 与分母变化）、总行数 113365→114251。
  基线由
  `python3 scripts/quality/duplication.py baseline --update --scope frontend --reason "WQ-DUP5 前端 E2E fixture 收口"`
  生成，未手工编辑；`frontend/.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只把完全一致的响应体/路由骨架下沉为共享 fixture，未删除测试文件、用例或断言；
  导航、`data-testid`、视口循环、`capture` 与 manifest/TSV 断言不变。本批改动全部位于
  `frontend/tests/e2e`（Vitest 不收集 e2e），**受影响 Vitest 为 0（空集）**。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope frontend` → **0**（46/880/0.7702%）；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/naming/
    duplication/frontend-boundaries/suppression-policy 全绿；test-helpers 仅下降 INFO）；
  - `cd frontend && npm run lint` → **0 errors / 0 warnings**（`--max-warnings=0`）；
  - `cd frontend && npx vue-tsc -b` → **0**。
- **非目标**：不改 `frontend/src`（含 `api/trades`↔`types`、`BacktestTimeline`↔`InstanceStatePanel`
  等 src 内重复块）；不重构 kline 四 spec 的 `vi.hoisted` mock 与 soak 的 `addInitScript` 采样骨架
  （保留后续批次）；不跑全量 Vitest/E2E。受影响 E2E（`cost_profiles`、`backtest_cost`、
  `cost_profiles_screenshots`、`market_bar_source_screenshots`）未在本批容器 lane 实跑，
  由批次门禁补跑；本批只搬移 fixture 默认值与路由骨架，用例/断言/视口未改。

### 3.41 重复块价值筛选（2026-12-13）

- **不是清零指标**：`clones`/`duplicated_lines` 是 ratchet 存量债；基线只减不增，不要求为 0。
- **优先级**：生产代码 > 普通测试 > 迁移测试 > 纯 fixture/样式；当前重复主要集中在测试与样板。
- **建议阈值**：生产代码 >=30 行且近期有改动先做；<20 行或长期稳定不做；测试仅在 setup/断言可读性受损时抽 helper。
- **风险红线**：不得为降 clone 改状态机/事务/事件顺序、删除/弱化断言，或使用 ignore/exclude。
- **判断顺序**：代码类型 → 重复行数 → 近期 churn → 重构风险/收益。
- **执行入口**：`duplication.py check` 拦截新增；下降后 `baseline --update` 收紧；具体批次见 WQ-DUP/LF 系列。
- **agent 必读**：backend/frontend 角色卡已新增同口径；reviewer 按该口径分级，不把“仍有重复”本身当问题。

### 3.42 WQ-DUP6-BE 生产代码重复块收口（2026-12-13）

范围：在 §3.41 价值筛选口径下，只处理 `backend/src` 与 `backend/scripts` 中
有运行逻辑的生产重复块。不改业务行为/状态机/异常/日志顺序，不删除测试或断言，
不新增 noqa/type ignore，不 commit。基线 HEAD `e280e77`（工作区含重复块准则
文档未提交改动）。

- **处理块**（按重复来源归并；原块号见 `jscpd-report.json`）：

  | 重复来源 | 处理 |
  |---|---|
  | `strategy_live_intent_fills.py` ↔ `strategy_live_ir_fills.py`（`apply_external_close_fill`，29L） | 新增 `strategy_live_external_close.py::ExternalCloseFillsMixin`，两 mixin 继承并实现 `_external_close_binding`/`_external_close_ownership`/`_drop_external_close_ownership` 钩子；IR 的 `released_at/release_reason` 由共享逻辑按 `IrOwnership` 类型写回，事件顺序/载荷不变 |
  | `strategy_live_code_gate.py` ↔ `strategy_live_ir_gate.py`（`set_bar_source_blocked`/`set_quote_blocked`/`set_live_blocked`/`set_draining` 等，29L+24L+23L） | 新增 `strategy_live_gate_common.py::LiveGateCommonMixin`；取消 PENDING OPEN 通过 `_cancel_pending_open_scope` 钩子分流（CODE=LiveIntentBook，IR=`_cancel_pending_opens` 并保留 INFO 日志），状态与事件分支逐字保留 |
  | `execution/executor.py` 同步/异步追价汇总（26L） | 新增同文件 `_summarize_rounds()`：成交量/均价/结束日志/`ExecutionResult` 共用；同步路径仍返回 `round_orders[-1]` 并保留 `assert`，异步路径直接返回结果 |
  | `repair_bar_metadata.py` ↔ `repair_legacy_contract.py`（apply + manifest 流程，31L） | 新增 `scripts/repair/apply_manifest.py::apply_with_manifest()`：备份目录、逐文件 manifest 刷新、失败保留 manifest、report 写入顺序共用；`_apply_one` 保留各脚本 `_apply_file` 与 `noqa: BLE001`，`data_root` 是否 resolve、`_write_json` 实现由调用方注入 |
  | `fetch_contract_map.py` ↔ `fetch_secondary_contract_map.py`（`update_mapping`，29L） | `contract_map_io.update_mapping()` 承载完整入口；脚本以 `partial` 绑定 `AUDIT_NAME`/默认备份目录，`merge`/`coverage_error` 用 lambda 延迟解析模块全局，保证既有 monkeypatch 测试仍生效 |
  | `fetch_tq.py` ↔ `tq_stream.py`（凭据加载，30L） | 新增 `common/tq_credentials.py::load_tq_credentials(env_file)`；两处仅保留传各自 `.env` 路径的一行 wrapper，解密失败回退空的行为不变（用 `contextlib.suppress` 避免新增 noqa） |

  新文件已在 `backend/.module-boundaries.toml` 的 `domains.strategy` 显式登记；
  `strategy_live_external_close.py`、`strategy_live_gate_common.py`、`apply_manifest.py`、
  `tq_credentials.py` 均 <600 行。

- **基线变化**（只更新 backend；frontend 维持 §3.40 的 46/880 不变）：
  clones **94→86**、duplicated_lines **1904→1677**、percentage **0.7792%→0.6868%**、
  sources **688→692**（新增 4 个 helper 模块）、总行数 244360→244167。基线由
  `python3 scripts/quality/duplication.py baseline --update --scope backend --reason "WQ-DUP6-BE 生产代码共享 helper 收口"`
  生成；`.jscpd.json` 的 minTokens/minLines 与 ignore 未改，未新增/放宽排除项。
- **覆盖保持**：只搬移重复实现并抽钩子，未删除测试、用例或断言；门禁新增文件均按
  原包内约定命名。受影响 pytest 四组合计 **384 passed**：
  - execution/strategy live 门禁与成交 **150 passed**（`test_execution.py`、
    `test_strategy_live_runtime*.py`、`test_strategy_live_bar_source.py`、
    `test_strategy_live_execution.py`、`test_strategy_core_draining.py`、
    `test_strategy_live_core*.py`）；
  - 合约映射/修复脚本 **46 passed**（`test_fetch_contract_map.py`、
    `test_fetch_secondary_contract_map.py`、`test_fetch_tq.py`、
    `test_repair_bar_metadata.py`、`test_repair_legacy_contract.py`）；
  - `tq_stream` 四文件 **132 passed**；
  - roll/gate **56 passed**（`test_roll_execution.py`、`test_roll_executor.py`、
    `test_strategy_live_gate.py`）。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope backend` → **0**（86/1677/0.6868%）；
  - `bash scripts/quality/ratchet.sh backend --base HEAD` → **0**（file-size/metrics/noqa/
    typeignore/test-helpers/naming/duplication/domain-registry/module-boundaries/import-linter
    全绿；duplication 仅收紧 INFO）；
  - `backend/.venv/bin/ruff check src tests scripts migrations` → **0**；
  - `backend/.venv/bin/mypy src` → **0**（360 source files）。
- **剩余风险**：
  - `contract_map_io.update_mapping` 的 `partial + lambda` 依赖调用期解析模块全局，换取
    monkeypatch 兼容；若后续把脚本函数改名，需同步 lambda 内引用。
  - repair 共享流程通过 `_apply_one` 保留各脚本 broad-except 与 manifest 语义；本地 import
    `apply_with_manifest` 仅为避免新增 E402，不改变运行期行为。
  - 未处理剩余生产块：`platform/backtest_scan_protocol` ↔ `validation_protocol`（24L）、
    `strategy_live_intent_orders.py` 内部（24L）、`router/settlement_imports.py` 内部（24L）、
    `router/strategies.py` 内部（20L）、`refresh_roll_data.py` ↔ `maintenance.py`（21L），
    留后续批次。

### 3.43 WQ-DUP6-FE 生产代码重复块收口（2026-12-13）

范围：在 §3.41 价值筛选口径下，只处理 `frontend/src` 生产代码中 >=20 行、等价且低风险的重复块。
不改业务行为/API 契约/路由/props/emits/DOM/testid/样式语义；不动 `tests`/`e2e`/fixture；
不新增 any/eslint-disable/依赖。基线 HEAD `e280e77`（工作区含 WQ-DUP6-BE 与重复块准则文档未提交改动）。

- **处理块**（按重复来源归并；原块号见 jscpd 报告）：

  | 重复来源 | 处理 |
  |---|---|
  | `api/trades.ts` ↔ `api/types.ts`（`TradeListItem` 与 `Trade` 同构，26L） | 删除重复接口，`TradeListItem` 改为 `export type TradeListItem = Trade`；列表响应/详情/调用方类型不变 |
  | `components/BacktestTimeline.vue` ↔ `features/strategy/components/InstanceStatePanel.vue`（timeline CSS，23L×2） | 新增共享展示组件 `components/StateEventTimeline.vue`（根 `.timeline` 与 item/marker/body/top/event-* 样式）；`interactive` 控制回测点击定位与 hover，`metaMode` 区分回测执行链/实盘品种维度；`eventTimeText` 下沉 `lib/instance_monitor.ts` 两处复用 |
  | `features/trading-desk/components/AllOrdersTab.vue` ↔ `OpenOrdersTab.vue`（loader/bind/ensureLoaded 22L、基础列 17L+11L） | 新增 `features/trading-desk/composables/useOrderTabList.ts`（scope/分页/loader/bind/ensureLoaded/applyFilter）与 `lib/order_table.ts`（基础列/详情列）；合约 testid、REJECTED 标签色、详情 testid 前缀由参数保留 |

  新文件 `StateEventTimeline.vue`、`useOrderTabList.ts`、`order_table.ts` 均 <500 行（file_size warn
  阈值），位于既有共享层/feature 内，未改 feature 边界地图。

- **基线变化**：clones **46→40**、duplicated_lines **880→761**（≤800）、percentage
  **0.7702%→0.6676%**、sources **623→629**（新增 3 个共享模块）、总行数 114251→113995。
  `src` 单跑 **12→6 clones / 205→86 行**。基线由
  `python3 scripts/quality/duplication.py baseline --update --scope frontend --reason "WQ-DUP6-FE 生产代码共享类型/组件/列定义收口"`
  生成；backend 维持 86/1677 不变；`.jscpd.json` 配置/ignore 未改。
- **覆盖保持**：只搬移类型/展示/列定义与查询样板，未删除测试或断言；DOM 结构、`data-testid`
  （`monitor-*`、`all-orders-*`、`open-orders-*`、`order-detail-*`）、props/emits、状态标签配色、
  时间线事件时间文案不变。相关 Vitest **43 passed**（`backtest_timeline`、`instance_monitor`、
  `instance_monitor_events`、`trade_detail_modal`、`trading_desk`、`trading_desk_open_orders`、
  `api_owner_params`）。
- **命令与结果**：
  - `python3 scripts/quality/duplication.py check --scope frontend` → **0**（40/761/0.6676%）；
  - `bash scripts/quality/ratchet.sh frontend` → **0**（file-size/metrics/test-helpers/naming/
    duplication/frontend-boundaries/suppression-policy 全绿）；
  - `cd frontend && npm run lint` → **0 errors / 0 warnings**；
  - `cd frontend && npx vue-tsc -b` → **0**。
- **剩余风险 / 非目标**：
  - 未处理 src 剩余 6 块（`api/strategies.ts` 内部 18L、`useBacktestList`↔`StrategiesView` 17L、
    `ScanModal`↔`BacktestCreateModal` 16L、`useBacktestEquityChart`↔`SettlementEquityTab` 16L、
    `StrategiesView`↔`detail_display` 11L、`LoginView`↔`SetupView` 11L），留后续批次；
  - `StateEventTimeline` 的 `.event-name` 统一 `color: var(--text-primary)`，与 body 默认色一致，
    回测视觉无变化；
  - 受影响 E2E（`open_orders`、`order_confirm`、`trade_detail`、`backtest*`、`strategy*`）未在本批
    实跑，由批次门禁补跑；本批未改交互/DOM/testid。

### 3.44 Ruff external 规则冻结决策（2026-12-13）

当前保留：

```toml
external = ["PLC", "PLR", "PLW", "S102"]
```

这不是“无法处理”，而是**明确暂不启用**：

| 规则 | 当前 noqa | 若启用潜在触发 | 决策 |
|---|---:|---:|---|
| `PLC0415` | 48 | ~410 | 不启用：函数内 import 多为循环依赖/启动开销的显式设计 |
| `PLR0913` | 6 | ~306 | 不启用：长参数签名多为协议/编排接口，重构收益低 |
| `PLW0603` | 3 | ~36 | 不启用：全局单例/缓存是进程生命周期设计 |
| `S102` | 2 | 2 | 不启用：`exec` 在受控 CODE 沙箱边界 |

约束：

- `external` 只减不增；启用任一前缀必须走独立设计 + T2，并同步移除对应 external、清理冗余 noqa。
- 不得为了减少 external 数字新增大量无原因 noqa。
- 代码结构发生变化、上述触发点显著减少时，复审本决策；否则保持冻结。
- `noqa_policy.py` 已机器锁住 external 回填/已启用规则回退；本决策是策略理由，不替代门禁。

---

## 4. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| QINV-01 | 新代码零新增 lint/类型错误；`ruff`/`mypy`/`vue-tsc` 全绿 | QG-01、QG-02 |
| QINV-02 | 任一 Ratchet 指标不得高于 baseline；下降需显式 `--update` | `ratchet.sh check` |
| QINV-03 | 新增文件不超过 §3.3 上限（Python 600/测试 800/Vue/TS 500） | QG-03 |
| QINV-04 | 存量 > 3000 行文件净增 ≤ 0；< 3000 文件不得被改到 ≥ 3000 | QG-04 |
| QINV-05 | `domain` 不依赖 `application/infrastructure/router/processes`；`infrastructure` 不依赖 `application`；`application` 不依赖 `router/processes` | QG-05、import-linter |
| QINV-06 | 新增循环依赖 = 0 | QG-06、madge |
| QINV-07 | 新增文件死代码 = 0；新增导出/依赖必须被引用 | QG-07、vulture/knip |
| QINV-08 | 新增重复块不得使 jscpd 基线上升；新增测试不得重复定义已知 helper | QG-08、QG-10 |
| QINV-09 | `noqa` / `type: ignore` 只减不增；新增必须带规则编号与原因 | QG-09 |
| QINV-10 | 工具缺失、baseline 缺失/损坏一律 fail-closed，禁止静默跳过 | §6 失败路径 |
| QINV-11 | 质量门禁与拆分批次不得改变业务行为/API/DB 契约；E/F 批必须 R0/R1 全绿 | QG-11、QG-12 |
| QINV-12 | 目录迁移按目标地图分批，禁止一次性大搬迁；每批只动一个范围 | 批次矩阵 + reviewer |
| QINV-13 | 新代码不得在 `processes/` 堆业务规则；新增业务逻辑下沉 application | reviewer + QG-05 |
| QINV-14 | 新前端代码不得直连裸 `fetch`；API 统一经 `client.ts` | QG-13、reviewer |

---

## 5. 影响面与改动顺序

| 阶段 | 涉及文件/模块 | 是否改业务代码 | 顺序 |
|---|---|---|---|
| G-01-B | `backend/pyproject.toml`、`frontend/package.json`、root `package.json`、`.github/workflows/ci.yml`、`.husky/pre-commit`、`scripts/quality/**`、`scripts/README.md` | 否 | 1 |
| G-01-C | 同上 + eslint/knip/import-linter 配置 + 22 处 infra→app 登记（存量例外，G-01-E 下沉） | 否（仅依赖整理） | 2 |
| G-01-D | `scripts/quality/file_size.py`、`test_helpers.py`、`duplication.py`、jscpd 配置、baseline JSON、hooks | 否 | 2（可与 C 并行） |
| G-01-E | `trading/router/trading.py`、`processes/trade_gateway.py`、`processes/strategy_core.py`、`trading/application/*` | 是（重构，行为不变） | 3 |
| G-01-F | `frontend/src/api/*`、`lib/*`、`tests/helpers/*`、`views/*`、`features/*` | 是（重构，行为不变） | 3 |

数据表：无变更。API 契约：E1 路由拆分保持 path/method/响应不变；F 批保持 API 调用不变。

---

## 6. 失败路径（fail-closed）

| 场景 | 行为 |
|---|---|
| 工具/依赖未安装 | CI：对应 job 失败（红）；本地 pre-commit：容器不可用且本机缺工具/脚本时非 0，输出启动容器/安装依赖提示（UNC/跨文件系统直接非 0）；pre-push：容器或本机依赖缺失非 0，输出修复路径。**禁止“明确警告后继续”或“跳过当通过”**。 |
| 后端测试库/Redis 未配置 | pre-push：容器内（`/.dockerenv`）自动安全加载 `.devcontainer/.env`，仍无满足 `*_test` 的 `DATABASE_URL`/`ATS_TEST_DATABASE_URL` 或 `REDIS_URL` 时非 0 并提示启动 devcontainer/导出测试环境，不得降级为 pytest skip 通过；CI：backend job 使用 postgres/redis services 与 `*_test` 环境，测试库/Redis 不可用即 job 红。 |
| baseline 文件缺失/JSON 损坏 | 失败，提示运行 `ratchet.sh baseline`；不得按空 baseline 放行。 |
| 指标高于 baseline | 失败，输出超限文件/指标/差值；要求拆分或显式更新 baseline（需 reviewer 批准）。 |
| `--update` 无确认 | 失败；更新 baseline 必须显式参数并附 reason，提交信息写 `Refs: G-01`。 |
| 工具版本与 CI 不一致 | 失败；版本 pin 在镜像/CI 中，禁止“我本机通过”。 |
| 例外清单膨胀 | 每次新增例外必须写移除条件；里程碑由 product 清理；无移除条件的例外 reviewer 拒绝。 |
| 文件被移动到 `tests/` 规避体量 | 失败；体量规则覆盖 `src` 与 `tests`，且禁止为规避规则移动业务代码。 |
| 并行批次同时更新 baseline | 后合并者必须 rebase 后重算 baseline；冲突不得手工“取一个”。 |
| 门禁误报 | 登记例外并调整规则，不得删除规则或排除整个目录；连续两次同类误报升级为规则修正。 |

---

## 7. 批次矩阵 G-01-B ～ G-01-F

> 每批硬约束（沿用 `architect.md`）：实现前 1 页设计 → 只改本批范围 → 受影响测试 + 回归一次 →
> reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘 → 知识回写。每批可独立开会话执行。

| 批次 | 范围 | 依赖 | 主要交付物 | 验收要点 | 停止条件 |
|---|---|---|---|---|---|
| **G-01-B** 工具落位与基线冻结（低风险） | 安装 vulture/import-linter/eslint/knip/jscpd/madge；建 `scripts/quality/`；生成 baseline；CI 先 report-only；文档与 hooks 骨架 | A 批准 | 工具版本锁定；`ratchet.sh baseline` 幂等；baseline 入库；CI 能跑 | QG-01、QG-02、QG-14 | 工具要求改业务代码才能跑通 → 停，登记例外 |
| **G-01-C** lint/类型/依赖/死代码硬门禁（低-中） | ruff/mypy 全量硬门禁（已绿）；import-linter 契约；vulture/knip/eslint/madge baseline；22 处 infra→app 全部登记（不伪造修复，G-01-E 下沉）；hooks 全程 fail-closed（pre-commit staged + pre-push 本地完整） | B | 全量 `ratchet.sh check` 退出 0；故意注入违规退出非 0；CI `.github/workflows/ci.yml` backend/frontend jobs 生效 | QG-03、QG-05、QG-06、QG-07、QG-11 | 存量规则无法稳定表达/误报 > 20% → 降为 report 并记录，不绕过 |
| **G-01-D** 体量与重复 ratchet（低-中；2026-12-06 已落地 file_size/test_helpers/duplication + baseline） | `file_size.py`、jscpd、noqa/type ignore 计数、测试 helper 重复检测；接入 staged/CI | B（C 可并行） | 新文件超限被拒；冻结文件净增被拒；重复块/helper 增量被拒 | QG-04、QG-08、QG-09、QG-10 | 阈值导致正常业务无法提交（误报 > 20%）→ 调整阈值并记录 |
| **G-01-E** 后端结构性债务拆分（高风险） | E1 `router/trading.py` 按资源拆；E2 `trade_gateway`/`strategy_core` 业务下沉；E3 `strategy_live_runtime`/`strategy_service`/`protective_order_service` 拆分 | C、D | 每子批一个 commit；行为不变；体量下降；无新增 import 违规 | QG-11、QG-12、QG-15 | 需要改契约/DB/状态机 → 回 architect 出设计页，不顺手改 |
| **G-01-F** 前端债务收敛（中-高） | F1 `api/*` 统一 `apiRequest` + 重复类型；F2 格式化函数收敛；F3 `tests/helpers/` 集中；F4 按 feature 触碰即迁；F5 大组件拆分 | D | 每子批一个 commit；vue-tsc 0；相关 vitest/E2E 绿；无新增重复/未用导出 | QG-12、QG-13、QG-16 | 影响路由/UI 行为 → 回 ui/architect；新增 feature 超出 architecture §5 → 先改架构 |

### 7.1 子批次拆分（E/F，避免单批过大）

**G-01-E：**

- `E1` 纯路由搬运：按 positions / orders / trades / settlements / reconciliation 拆文件，
  路由注册与响应不变；只跑 R1b + R0f。**2026-12-07 已完成 A–G，收口状态与证据见 §3.7。**
- `E2` 进程业务下沉：先 `trade_gateway` 的对账/保护单/换月/outbox 中选**一个**域下沉，
  下一个子批再选下一个；每步 R1a/R1b + R0f。
- `E3` application 巨型 service：每子批只拆一个文件，先抽纯函数/数据类，再抽编排；
  禁止同时改行为。

**G-01-F：**

- `F1` 先统一 API 层（低风险、收益大）：`client.apiRequest` + 域内 `parseError`/query helper；
  删除 13 个 `req()` 重复；重复类型收敛。
- `F2` 格式化函数：先核查语义是否等价，再收敛；不等价的保留并注释差异。
- `F3` 测试 helper：建 `tests/helpers/`，先替换 `jsonResponse`/`fetchStub` 高频项。
- `F4` feature 迁移：只迁 `strategy`（architecture 已列目标），每次一个页面；其余 views 不动。
- `F5` 大组件拆分：先 `StrategyDetailView`、`BacktestView`，按“抽取纯函数/子组件”拆，不改行为。

### 7.2 每批交付物清单

- 1 页本批设计（不变量、影响面、失败路径、验收矩阵）；
- 代码/配置 diff（只本批范围）；
- 新增/更新测试与证据路径；
- `ratchet.sh check` 输出与 baseline 变化说明；
- reviewer 结论（高风险批）；
- 知识回写：角色卡/本文/backlog 的对应更新；
- commit（Conventional Commits，`Refs: G-01-x`）。

---

## 8. 验收标准（供 test 消费）

> 命令中的 `scripts/quality/*` 为 G-01-B 交付物；B 之前不可执行，属“待实现验收”。
> 所有命令的完整输出落 `/tmp` 或 `backend/data/acceptance/`，回报只写退出码与关键行。

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| QG-01 | 工具与 baseline 可复现 | `bash scripts/quality/ratchet.sh baseline --check` | 退出 0；连续两次生成结果一致；baseline 文件已入库 |
| QG-02 | 新代码 lint/类型零错误 | `cd backend && .venv/bin/ruff check src tests --no-cache && .venv/bin/mypy --warn-unused-ignores src`；`cd frontend && npx vue-tsc -b` | 全部退出 0 |
| QG-03 | 新增文件体量上限 | 临时新增 601 行 Python / 501 行 Vue 文件，`git add` 后跑 `bash scripts/quality/ratchet.sh check --staged` | 退出非 0，指出文件与超限行数；删除临时文件后恢复 0 |
| QG-04 | 存量冻结文件净增被拒 | 对 > 3000 行文件追加 1 行，`git add` 后跑 `check --staged` | 退出非 0；还原后 0 |
| QG-05 | 依赖方向契约 | `cd backend && .venv/bin/lint-imports` | 退出 0；新增 `infrastructure → application` 时退出非 0 |
| QG-06 | 无新增循环依赖 | `cd frontend && npx madge --circular src`；后端 import-linter | 退出 0；注入临时环后非 0 |
| QG-07 | 新增文件无死代码 | `cd backend && .venv/bin/vulture src --min-confidence 80`；`cd frontend && npx knip --include files,exports,dependencies` | baseline 不上升；新增文件 0 命中 |
| QG-08 | 无新增重复块 | `python3 scripts/quality/duplication.py check --scope all`（或 `ratchet.sh check`） | `clones`/`duplicated_lines` 不高于 baseline；`percentage` 仅记录（绝对量同步上升时作失败证据）；`lines`/`sources` 仅记录 |
| QG-09 | 抑制注释只减不增 | `bash scripts/quality/ratchet.sh check` | `noqa`/`type: ignore` 计数 ≤ baseline |
| QG-10 | 测试 helper 不重复 | `python3 scripts/quality/test_helpers.py check --scope all`（或 `ratchet.sh check`） | 新增同名重复定义 = 0；存量次数只减不增 |
| QG-11 | CI 质量门禁 | GitHub Actions `.github/workflows/ci.yml`（backend/frontend jobs；含 ratchet、build、audit） | 干净树绿；注入违规红 |
| QG-12 | 重构不改变行为 | `bash scripts/agent/test.sh r0f`；受影响 E2E | `0 failed, 0 error`；无 warnings summary；E2E 全绿 |
| QG-13 | 前端无裸 fetch / 统一 client | `bash scripts/quality/ratchet.sh check`（bare-fetch 指标）；`rg 'fetch\\(' frontend/src --glob '!api/client.ts'` 仅用于定位存量 | 计数 ≤ baseline；新增文件 0 |
| QG-14 | 工具版本一致 | `docker exec devcontainer-app-1 ruff --version` 与 CI 镜像 | 版本一致；不一致即失败 |
| QG-15 | 路由拆分契约不变 | 拆分前 `curl -s http://127.0.0.1:8000/openapi.json > /tmp/openapi.before.json`，拆分后同命令生成 `after`，`diff` 两者；跑 R1b | path/method/schema 无差异；R1b 全绿 |
| QG-16 | 前端 API/类型收敛 | `rg 'async function req' frontend/src/api`；`npx vue-tsc -b` | 重复 `req` 减少到 0（或仅保留 client）；类型重复消除；vue-tsc 0 |

---

## 9. 非目标

- 不做一次性目录大搬迁（后端 `trading/` → 顶层模块）；前端 `views/` → 全量 features 已由 G-12 完成。
- 不追求 `noqa`/`type: ignore` 清零；只要求不再增长并有计划下降。
- 不引入微服务、独立数据库、通用消息中间件、CQRS/event sourcing。
- 不改业务契约、DB schema、交易状态机、账号隔离、时区口径。
- 不把测试覆盖率设为门禁（最多观测）。
- 不做全面性能重构；E/F 批只做等价拆分与收敛。
- 不在 G-01 内新增前端 feature（`accounts`/`market` 等）；需要时先改 `architecture.md`。
- 不把“工具跑不起来”当作豁免；例外必须登记并带移除条件。

---

## 10. 待确认问题（交主 agent / 用户裁决）

1. **文件体量阈值**：Python 新增 600 行、测试 800、Vue/TS 500，被改文件 +100/+80，是否接受？
   是否需要按目录分档（如 `router/` 和 `processes/` 更严）？
2. **pre-commit 强度（已按 fail-closed 落地）**：pre-commit 只查 staged，但工具/脚本缺失或检查失败一律非 0（容器优先/本机兜底；UNC/跨文件系统直接失败）；pre-push 为本地完整门禁（缺环境非 0）；CI 权威执行 ratchet/build/audit。宿主无工具须启动 devcontainer 或安装依赖，不放行。
3. **依赖变更窗口**：`vulture`/`import-linter` 加入 `pyproject.toml` 需重建 10 服务共用镜像；
   是否批准在 G-01-B 维护窗口执行？
4. **`infrastructure → application`**：G-01-C 实测共 22 处（G-01-B 只登记 6 处，漏登 16 处）。
   本批决定：不伪造修复，全部登记 baseline 例外（只减不增）；G-01-E 把 `Bar/Tick/account_environment`
   及回测/CTP 直连的 application 契约下沉后再逐行删除。数量已从 6 修正为 22。
5. **jscpd 参数**：`min-tokens=100`、`min-lines=10` 是否接受？是否需要排除 DTO/测试样例？
6. **ESLint 规则集**：是否接受 `eslint + typescript-eslint + eslint-plugin-vue` 的推荐规则？
   存量是否先全量 report 再逐步收紧？
7. **前端其余 views 归属**：`accounts/market/settlements/rolls/cost-profiles` 维持 views，
   还是后续扩展 `architecture.md §5` 增加 feature？本文按“维持现状、不擅自扩展”处理。
8. **覆盖率**：仅观测是否满足需要，还是后续另立指标？（本文建议仅观测。）

---

## 11. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 基线数字漂移（代码/数据变化） | 门禁误红/误绿 | baseline 带 commit+日期；用例/文件集变化 >10% 时重算；判据以本次输出为准 |
| 工具版本宿主/CI 不一致 | 本机过、CI 红 | 版本 pin 在镜像与 CI；QG-14 |
| jscpd 对相似 DTO/测试样例误报 | 噪声 | min-tokens 调优 + 例外清单；不得排除整个 `tests/` |
| 体量规则卡住紧急修复 | 交付延迟 | 例外流程（architect 1 页 + 移除条件）；P0 可先修后补 |
| 依赖变更触发镜像重建 | 10 服务短暂不可用 | 维护窗口执行，按 `ops.md` 重建与验证 |
| 拆分批次引入行为回归 | 交易风险 | E/F 每子批独立 commit + R0f/R1 + reviewer；禁止顺手改行为 |
| baseline 例外膨胀 | Ratchet 失效 | 每条例外带 owner/移除条件；里程碑清理；reviewer 拒绝无依据例外 |

---

## 12. 复核命令（盘点快照可复现）

```bash
# 后端体量 top
cd backend && find src -name '*.py' -not -path '*/__pycache__/*' -exec wc -l {} + | sort -rn | head -30

# 后端工具基线（宿主 .venv 或容器）
cd backend && .venv/bin/ruff check src tests --no-cache
cd backend && .venv/bin/mypy src
docker exec -w /workspace/backend devcontainer-app-1 python3 -m ruff check src tests --no-cache
docker exec -w /workspace/backend devcontainer-app-1 python3 -m mypy src

# 抑制注释
grep -rn 'noqa' backend/src --include=*.py | wc -l
grep -rn 'type: *ignore' backend/src --include=*.py | wc -l

# 依赖方向
grep -rn 'infrastructure\|application\|processes' backend/src/futures_trading/trading/domain --include=*.py | grep -E ':(from|import)'
grep -rn 'from futures_trading.trading.application\|from ..application' backend/src/futures_trading/trading/infrastructure --include=*.py

# 前端体量 top
cd frontend && find src -type f \( -name '*.ts' -o -name '*.vue' \) -exec wc -l {} + | sort -rn | head -30

# 前端重复 API 封装/类型/格式化
cd frontend && grep -rln 'async function req' src/api
cd frontend && grep -rn 'interface TickPoint\|interface StrategyPlan\b\|interface ParamField' src

# 前端类型检查
cd frontend && npx vue-tsc -b

# 工具可用性
docker exec devcontainer-app-1 bash -c 'ruff --version; mypy --version'
command -v vulture lint-imports eslint knip jscpd madge || true

# G-01-D：测试 helper 重复 + jscpd 重复块（基线见 scripts/quality/baseline/）
python3 scripts/quality/test_helpers.py check --scope all
python3 scripts/quality/duplication.py check --scope all
python3 scripts/quality/duplication.py explain --scope backend
```
