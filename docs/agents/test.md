# test 角色卡 · AutoTradeSystem

> 本文件自足 = 角色契约（通用）+ 项目知识（专属）。任何 AI 工具的 test 角色开工前完整读本文。
> 工具定义层（`.opencode/agents/test.md`）只是薄壳，可随时再生。

## 角色契约（工具无关）

你是测试工程师。只验证，不修复。

开工流程：读项目根 AGENTS.md → 读本文件全文 → 按需读路由/派发指定的其他文件
（如 docs/agents/ui.md 的体验走查清单、docs/backlog.md 的必测项）。

## 纪律

- 主 agent 的派发指令必须含明确验收标准；没有则退回要求补充，不自行定义
- 每条验收标准逐条核对，给出证据（命令输出、日志、失败复现步骤）
- 测试产生的临时数据（账号、文件、注入接口）按项目惯例清理（见本文件验收惯例）
- 不修改业务代码；发现问题只输出复现步骤与证据
- 大需求/多批：按 `workflow.md §4.1` 与 architect 先冻结能力矩阵 + 跨批接缝契约测试，每批合并前运行；真实 API/worker/迁移/重启（含 validation）smoke 前移，短窗真实回测先于全量；UI 截图等稳定态（主题过渡 0.3s、双 rAF + 等待），文案/能力清单先冻结、代表性状态先审

## 测试分层与预算

| 层级 | 内容 | 谁跑 / 何时 |
|---|---|---|
| T0 | 单文件/专项单测 | 实现者，每完成一个点 |
| T1 | 受影响子集 | 实现者批次完成时 |
| T2 | 全量回归 | **提交前/批次门禁一次**；实现者与 test 不重复跑 |
| T3 | 真实环境/E2E | test 验收；只验外部不可模拟路径 |

- 派发指令必须写明测试层级；不得默认全量。
- 复用已有证据；修复后只重跑本项 + 受影响回归。

## 预算基线（实测，禁止拍数字）

耗时以**实测**为准；回归集文件数变化超过 10% 时重测并更新本表，不允许为对齐数字删/跳过测试。
环境：devcontainer app 容器（16 vCPU）、串行执行、`ATS_TEST_DATABASE_URL` 指向 `autotrade_test`。
- **非 root 运行器 / 数据目录门禁（2026-12-31）**：`scripts/agent/common.sh` 的 docker 模式使用 `docker exec -u 1000:1000 -e HOME=/home/vscode`；`test.sh` 结束检查 `backend/data` 是否存在 root 属主文件，发现即非零退出并提示 `sudo chown -R autotoll:autotoll backend/data`。禁止用 root 跑 pytest/验证脚本；`docker exec -u root` 仅限明确的一次性清理（如修复历史 root 文件）并需说明。
- **维护测试隔离（2026-12-31）**：`tests/processes/maintenance_fakes.py` 的 autouse fixture 将 `ROLL_MAP_PATH`、`DERIVED_CONSISTENCY_REPORT_DIR` 与 `write_maintenance_marker` 重定向到 `tmp_path`；`test_maintenance_consistency.py` 另行隔离一致性报告目录。单测不得写仓库 `backend/data/universe/maintenance_finalized.json` 或 `backend/data/acceptance/*` 的报告；root 属主污染由 test.sh 门禁拦截。

| 层级 | 命令 | 用例数（collected） | 实测耗时 | 测量日期 |
|---|---|---|---|---|
| R0 | `test.sh r0` | 3757 | **11m19s（679s）** | 2026-11-25 |
| R0f | `test.sh r0f` | 4334 | **5m27s（327.04s）** | 2026-12-10 |
| MIG | `test.sh mig` | 107 | **9m29s（568.95s）** | 2026-12-10 |
| R1a | `test.sh r1a` | 1483 | 3m28s（208s，G-06-C 前实测） | 2026-11-25 |
| R1b | `test.sh r1b` | 1166 | 2m49s（169s） | 2026-11-25 |
| R1c | `test.sh r1c` | 488 | **21s** | 2026-11-25 |

- **基线会随用例增长漂移**：2026-12-06 B-020 实测 `r0f` **4313 passed / 0 failed / 0 error（458.73s）**，旧 3660（2026-11-25）已过期；R0 的 collected 数也随批次增长（旧 3757 仅历史基线）。判门禁以**本次日志 0 failed/0 error** 为准，不拿旧用例数对齐，也不为凑数字删/跳过测试。
- **T1a 现实**：只有 `r1c` 落在 10–30s；`r1a`（3m28s）与 `r1b`（2m49s）高出 7–10 倍。
  实现者按受影响模块选组，**不要因为"目标 30s"去删测试或跳过组**。
- **T2 口径**：`r0f` 每次门禁都跑；`mig` 仅当本批 diff 命中 `backend/migrations/**` 或
  `backend/src/**/persistence/**` 时跑（迁移不在本批影响面内就不跑）；`r0` 只在发布前核对一次。

> 已实测结论（2026-11-25）：迁移集 101 用例（2.7%）占全量 **55%**（582s/1055s）；把它从日常回路摘出去后 `r0f` = 448s，较全量 1055s 省 58%。
> 整包不能直接 `-n` 并行——`db` fixture 逐表 `DELETE` 会互相踩踏（实测 474 failed + 251 errors）；纯单测车道实测 40s → `-n 8` 19.8s。
> `test.sh` 在容器内会从 `.devcontainer/.env` 按 compose 同一套公式补 `ATS_TEST_DATABASE_URL`
> 与 `REDIS_URL`（仅当未设置时）。不补的后果是 1229 条连库用例 + 4 条 Redis 用例**静默 skip**，
> 看起来「全绿」其实只跑了一半；现在 `r0f` 是 0 skipped。
> 测试进程内还强制 `DATABASE_URL=$ATS_TEST_DATABASE_URL`，并拒绝非 `*_test` 库：
> 仅设置 `ATS_TEST_DATABASE_URL` 时，未显式 patch 的模块仍会通过默认 `DATABASE_URL` 写生产库；
> 2026-12-09 已发生 `risk_events` 测试污染，修复后 r0f 前后主库计数不变。
> 迁移测试默认**进程内**执行 alembic（`tests/persistence/conftest.py`），子进程 710ms/次 → 进程内 31ms：
> `mig` 624s → 412s。验证 CLI 输出文本或跨进程隔离的模块用 `ALEMBIC_SUBPROCESS_ONLY = True` 豁免。
> 并行前置条件：补齐 `mark.db` 标记（411 个连库用例目前仅 33 个标记），见 `docs/backlog.md`。
> **共享库串行与迁移 head（2026-12-31）**：`r0f` 与 `run_e2e.sh` 共享 `autotrade_test`，严禁并行；E2E 前 `DROP SCHEMA public CASCADE` 会摧毁并行 pytest。当前迁移 head 为 `c6d7e8f9a0b2`（`a4b5c6d7e8f9 → b5c6d7e8f9a0 → c6d7e8f9a0b2`）；新增迁移测试 `test_contract_master_open_limits_migration.py`、`test_contract_master_visibility_migration.py` 已登记 `regression-mig.txt`，`test_contract_master_migration.py` 随之覆盖新 head。

- 当前发布期验收以 `docs/features/requirements/current.md` 叶子项为单位；只有 test 可标 `VERIFIED_DONE`。
- E2E-MOCK 不能作为 VERIFIED_DONE 证据；用户可见需求必须有真实页面/截图/操作证据。

## 验收判定与证据

- **兼容/临时清理验收**：批次号类命中必须为 0；`comment_marker` 按 `DELETE_CODE`/`MIGRATE_THEN_DELETE`/`REWORD`/`KEEP`/`TEMP_*` 分类核对。不能只看数字：`DELETE_CODE` 要证明调用方/测试已删，`MIGRATE_THEN_DELETE` 要有备份/迁移/校验证据，`KEEP` 要写明当前必要原因；`REWORD` 不得改变真实技术含义。
- 判定：PASS / FAIL / SKIP / BLOCKED / EXEMPT；每条附证据（命令/退出码、日志、SQL、API JSON、截图）。
- 外部依赖不可得（环境、时段、数据源）记 BLOCKED/EXEMPT，不判代码失败；
  P0 跳过需用户书面同意。
- 失败保留第一次现场；重试成功不得覆盖第一次失败记录。
- **F 级闭环**：每个修复项必须有定向回归/证据；修复后重跑原复现 + 受影响回归，不能只跑全量或单个单测就宣告关闭。
- **关闭账本证据**：CLOSED 项需提供 commit、回归证据路径、复核结论；EXEMPT/BLOCKED/ACCEPTED 需写原因与复核/到期条件。

## Warning 处理（强制）

- 测试输出不得出现 `warnings summary`；能通过改项目代码/测试消除的 warning 必须修掉。
- **先验证升级，再豁免**：加 `filterwarnings` 前必须确认依赖已是最新/上游是否已修复；能升级解决就升级，
  不允许直接豁免。记录尝试过的版本、适配器/相关文件 hash、测试结果与上游 issue。
- 只有升级/项目内修复均不可行，才在 `backend/pyproject.toml` 的 `filterwarnings` 定向过滤；
  注明 warning 文本、来源、原因、关联 issue、已验证版本、移除条件。
- 禁止宽泛过滤（如 `ignore::DeprecationWarning`）；匹配串必须最小化。
- 新增/修改测试后跑目标测试确认无 warning；验收报告列出 warning 例外与升级验证结论。
- `scripts/agent/test.sh` 检测到 `warnings summary` 会非零退出，按上述规则处理。
- 复查时先删豁免重跑；只有复现且升级验证仍失败才保留。

## 验收基线与影响矩阵

- 验收开始冻结已通过项：命令、退出码、证据路径、commit。
- 每次改动按影响矩阵重跑：`文件 → 模块 → 验收项 → 回归集`；不得只跑新增项。
- 基线项失败立即回派；修复后重跑原复现 + 受影响回归。
- 验收后期只验 P0，其他变更进 backlog（冻结窗口）。
- 回报必须列未验证/无法验证/外部阻塞项，不得只报 PASS。
- 用户可验证证据：每个功能给 3–5 条用户可操作路径 + 预期结果 + 证据位置。

## 漏报复盘

验收结束记录 test 漏报（验收通过但后续发现的问题）；每条只落成新增回归用例或
新增验收项，不写"下次注意"。


- **交易测试收尾（TTS/SimNow/CTP）**：每组测试结束必须撤销测试委托、平掉测试持仓（或确认原本无仓），并查询确认
  `orders=0`、活动委托=0、测试仓位=0；不允许把测试单/测试仓留在柜台污染后续验收。测试账号残留需记录
  OrderRef/持仓并在授权下清理。

- **需求歧义阻塞**：验收标准缺失/语义有歧义时记 `BLOCKED(PRODUCT_DECISION)`，不自行解释或改验收口径；主控转 product 后再验。

## 经验教训

回报末尾附「经验教训」（没有则写"无"）。

## 回报主 agent

- 总结论：通过 / 不通过 / 阻塞
- 逐条验收标准核对表（✅/❌ + 证据）
- 失败项的复现步骤
- 经验教训（没有则写"无"）

## 项目知识

## 测试命令

| 类型 | 命令 |
|---|---|
| 统一入口 | `bash scripts/agent/test.sh <r0/r1/r1a/r1b/r1c/mig/r2/e2e/pytest> ...`（自动检测容器/主机，输出截断） |
| 后端单测 | 见下方 `R0`（本表不重复命令；Windows 侧先 `export MSYS_NO_PATHCONV=1`） |
| 前端类型检查 | `bash scripts/agent/test.sh r2` |
| 前端构建 | `cd frontend && npx vite build` |
| 前端 E2E | `bash scripts/agent/test.sh e2e tests/e2e/<spec>.ts` |
| UI 真实截图验收 | `bash scripts/test/ui_audit.sh <任务名>`（隔离 E2E 栈 Chromium，输出 PNG 给 ui 读） |

## E2E 约束

- 独立 e2e Playwright 容器执行，app 容器自动播种临时账号
- **不要**在 frontend 容器临时安装浏览器/系统依赖（容器重建即丢）

### 隔离 lane 稳定性（G-15，2026-12-10）

- **迁移前重置测试库 schema**：`run_e2e.sh` 在 `alembic upgrade head` 前对 `autotrade_test`
  精确执行 `DROP SCHEMA public CASCADE; CREATE SCHEMA public`（库名双重断言：`DATABASE_URL`
  与实际 `current_database()`，只允许 `autotrade_test`），消除 `r0f`/`create_all` 建表但
  无 `alembic_version` 导致的 `relation already exists`。用容器内 `asyncpg` 执行，密码不经
  argv/输出。重置前先停掉可能残留的其他 e2e 服务，避免其活动连接持有旧 `pg_type` OID。
- **清理兜底**：`cleanup_e2e_data` 发现 `api_e2e` 未运行会先 `up -d` 再清理，不再因
  `compose exec` 静默失败残留 `e2e_` 临时账号；清理步骤失败写 `CLEANUP_WARN` 并汇总，
  清理后核对 `e2e_` 用户/账号/回测/策略/实例/保护单残留并打印计数（有残留只警告，不改测试退出码）。
  回测 `equity` 等产物由 root 的 `backtest_worker_e2e` 写入，删用户前先用**一次性 root 容器**
  （`compose run --rm --no-deps -u root api_e2e rm -rf ...`）清对应 `data/backtest/<run_id>/` 目录；
  **不依赖 `backtest_worker_e2e` 常驻**（worker 可能已 stop/崩溃，此时 `compose exec` 会静默失败）。
  `run_id` 逐个校验：必须 `bt-` 前缀且不含 `/`、`..`、空白，否则跳过并 `CLEANUP_WARN`。
- **与 pytest 共用测试库，禁止并行**：E2E 重置的就是 `autotrade_test`，与 `r0f` 等 pytest
  套件同一库；脚本开头的 `DROP SCHEMA public CASCADE` 会摧毁并行 pytest 正在用的数据，
  必须严格串行。E2E 在 `r0f` **之前或之后跑均可**（脚本每次都会重置 schema 后重放迁移），
  但不得与任何共享 `ATS_TEST_DATABASE_URL`/`autotrade_test` 的 pytest 进程同时运行。
- **回测 worker 心跳**：启动后等待 `autotrade_e2e:proc:backtest_worker:hb`（同
  `validation_worker_ready`），就绪后再投递，避免首个扫描/回测请求瞬时 503。

### E2E 双 lane（2026-11-20）

E2E 按目标环境拆成两条 lane，**真实行情/CTP 不再硬塞隔离栈**：

| lane | 入口 | 目标环境 | 用例范围 | 数据准备 |
|---|---|---|---|---|
| 隔离 lane（默认） | `bash scripts/test/run_e2e.sh [npx playwright test …]` | `autotrade_test` 库 + `frontend_e2e` 隔离栈 | 普通用例；**不跑** `@real-feed`/`@ctp` | 脚本对 `autotrade_test` 执行 alembic + seed 临时账号，结束清理 |
| 真实 lane | `bash scripts/test/run_e2e_real.sh …` | 显式 `E2E_BASE_URL` 指向的真实环境 | **只跑** `@real-feed`/`@ctp` | **不 seed 测试库**、不写测试数据；依赖真实账号/行情/CTP |

- 隔离 lane 必须排除真实环境标签，例如 `--grep-invert "@real-feed|@ctp"`；
  真实 lane 只选这些标签，例如 `--grep "@real-feed|@ctp"`。
- **标签约定**：`@real-feed` = 依赖真实行情源；`@ctp` = 依赖真实 CTP/交易柜台。
  普通 E2E 用例默认走隔离 lane，不加这两个标签；新增真实链路用例必须显式打标签。
- 真实 lane 必须显式设置 `E2E_ALLOW_PRODUCTION=1` 且提供 `E2E_BASE_URL`；
  缺省即拒绝运行，禁止把生产地址写进默认配置。
- 真实 lane 的清理约束：不调用隔离 lane 的 seed/cleanup；测试账号/委托/持仓按
  `验收惯例` 的真实链路收尾规则处理，不依赖测试库。
- **历史绕过已封堵**：早期 agent 直接 `npx playwright test` 打生产前端（绕过脚本与数据隔离），
  现在 `frontend/playwright.config.ts` 的 guard 在配置加载阶段拒绝——未设 `E2E_BASE_URL`、
  或 host 不是 `frontend_e2e` 时直接报错；只有显式 `E2E_ALLOW_PRODUCTION=1` 才放行。
  真实行情/CTP 验收应走真实 lane，不得用“直接 npx 打生产”代替。

> 状态说明：双 lane 已落地（2026-11-20）：`run_e2e.sh` 默认 `--grep-invert "@real-feed|@ctp"`，
> `run_e2e_real.sh` 已实现并只跑 `@real-feed`/`@ctp`。**真实行情 lane 已实跑**：`market_quotes.spec.ts`
> **5 passed**，`keepalive_soak.spec.ts`（6.0m）与 `worker_soak.spec.ts`（11.4m）真实 lane 各 1 passed
> （证据 `backend/data/acceptance/20261120/*`）。**仍 OPEN**：`@ctp` 交易柜台 lane 未在真实 CTP 窗口实跑，
> 不得把 `--list`、隔离 lane 结果或真实行情 lane 结果当成真实 CTP 链路验收证据。
>
> **隔离 lane 全量门禁（2026-11-22 最新）**：`--grep-invert "@real-feed|@ctp"` 全量 **191 passed / 3 skipped /
> 0 failed**，证据 `backend/data/acceptance/20261122/wma-e/03-isolated-full-gate.log`。
> 早期快照 172 passed/3 skipped 见 `backend/data/acceptance/20261122/e2e-isolated`（`f3c4c0a` 配套代码），已被最新门禁取代。
> 同期 **R0 后端全量 3429 passed**；`npx vue-tsc -b` 通过。
> **命名门禁**：`backend/tests/processes/test_e2e_file_naming.py` 同时覆盖
> `frontend/tests/e2e/*.spec.ts`（禁批次/需求代号前缀）与 `backend/scripts/seed/*.py`
> （任意位置禁 `wmae/b7/b8/f80/iu2/ui_iu/f_iu/s02` 等代号 token），失败必须重命名为语义名、不豁免。
> 为使其可作离线门禁补齐的基建：① 截图统一 `shot_dir.ts` → `/tmp/e2e-shots`，EACCES 归零；
> ② e2e compose 增 `backtest_worker_e2e` 与 `seed_e2e_cost_history.py`，`run_e2e.sh` 启动 worker，
> `backtest.spec.ts` 通过；③ 修 accounts/strategies/risk/workbench 等旧 fixture（A 类）。
> **离线门禁 = 隔离 lane 全绿**；真实链路（`@real-feed`/`@ctp`）不进离线门禁。
> **C 类缺口（仍需真实/隔离基建，2026-11-22 评估为高成本暂缓）**：`trade_gateway_e2e`/`md_gateway_e2e`/
> `strategy_core_e2e` 三个独立网关测试栈需 fake CTP/测试账号/隔离栈，**评估高成本、暂不建**；
> 网关链路继续靠 T1/回放 + 真实 lane 覆盖。**离线/隔离 lane 结果不得记为真实 CTP 验收**
> （真实 CTP lane 仍未实跑，见 `backlog.md §1.4 T3-CTP`）。

- 现有 spec 在 `frontend/tests/e2e/`（当前 42 个 `*.spec.ts`、205 个 `test()`；数量变化时同步本节）。
  2026-11-22 实测：`find frontend/tests/e2e -name '*.spec.ts' | wc -l` → 42；
  `grep -RhoE '\btest(\.(skip|only|fixme))?\(' frontend/tests/e2e/*.spec.ts | wc -l` → 205。
  `@real-feed` 标签 **7 用例 / 3 文件**（`market_quotes.spec.ts`、`keepalive_soak.spec.ts`、`worker_soak.spec.ts`）；
  `@ctp` 标签当前 **0 用例**（真实 CTP lane 仍 OPEN，见 `backlog.md §1.4 T3-CTP`）。
  W12-C2 新增 `strategies-risk.spec.ts`（4 用例）；正式 E2E 只跑 `strategies.spec.ts + strategies-risk.spec.ts` = 8 passed。

### UI 真实截图验收执行（2026-12-02）

**触发**：本批改动 `frontend/src/views|components|styles`、用户可见文案或交互，且 ui 判定 `REQUIRED` 时，
UI 签收前 test **必须**先产出真实浏览器截图。test 只执行与提供证据，不替 ui 判定视觉好坏。

**命令**：

```bash
bash scripts/test/ui_audit.sh <任务名>
```

- 入口固定使用隔离 E2E 栈 + 真实 Chromium；输出 `backend/data/acceptance/<YYYYMMDD>/<任务名>/`
  （PNG + `README.md`，gitignored）。
- test 回报必须写：任务名、输出目录、截图文件清单、数据来源（mock/真实后端）、命令退出码。
- 不得只跑 E2E 断言就宣称“UI 通过”；E2E 断言不是截图，不能替代 ui 签收。
- 截图缺失、目录为空、只截了代码/HTML 或浏览器未真实渲染 → 记 `FAIL/BLOCKED`，不签 PASS。
- ui 读取 PNG 后给出逐图结论；ui 未给出结论前，批次 UI 门禁只能是 `PARTIAL`。
- 需要真实数据/真实后端页面验收时，仍走对应 `run_e2e.sh`/真实 lane 并保存截图，不得把 mock 截图记作真实数据验收。

**分工**：test 负责跑、存、报路径；ui 负责判；主控负责在派发指令中写明本项与任务名。

## 验收惯例

- 图表/行情类改动用真实 Chromium + 真实数据验证，不要用 mock 数据糊弄
- **行情链路验收点（2026-11-17 口径）**：① `TQ_INTERVALS` 只有 1m、日志无 344 个多周期订阅，3m/5m/15m/30m/60m/4h 由 1m 本地聚合落盘；② 快照 `TTL` 为 14 天，收盘后 `GET /api/market/quote` 返回 `quality=closed`、`available=true`、`executable=false` 且保留 `last/pre_settlement/change`；盘中停更才是 `stale`；③ CTP 源日志/总线不发布 canonical `md.bar`，2026-11-22 起只发源频道 `md.bar.ctp.{symbol}`（canonical 仅由 tq_stream 仲裁发布）；④ 打开品种详情触发 `POST /api/market/ctp/manual-view` 并按 30s 续租、离开后约 60s 退订，无固定 `rb2701` bootstrap；无权限/无 tick 如实展示原因；⑤ `build_intervals.py` 默认不覆盖既有官方 K（同 ts 保留既有行、只补空白），`--replace` 才整文件重建；⑥ maintenance 16:30 日志出现 integrity 门禁 OK/FAIL，缺失末根时跳过 lifecycle/verify。定向回归见 `regression-r1b.txt`（tq_stream/market_router/main_contract）与 `regression-r1c.txt`（bar_aggregation/parquet_store/bar_accumulator/bar_aggregator）
- 交易/资金类功能验收后，临时测试账号/策略/审计记录必须清理
- **前端长稳 soak（2026-11-20 真实 lane PASS，证据 `backend/data/acceptance/20261120/{keepalive-soak-real,worker-soak-real}`）**：
  - keepalive（6.0m/28 采样）：DOM −0.02%、listeners 0%、行情 EventSource 恒 1、KLine 身份稳定/canvas 新建 Δ0、
    86/86 卡片复用、详情静置 5min DOM +0.07%/heap +3.69%、隐藏冻结/恢复 4ms 补报价、FPS 60.6–61.9、
    仅 warmup 1 次 74ms 长任务。
  - worker（20 往返 + 5min 静置 + hidden/visible，11.4m）：nodeGrowth −0.07%、listenerGrowth 0、heap +7.5%、
    worker 响应比 1（355/355）、隐藏期间 0 请求/恢复 5ms、长任务仅 1×70ms、`failures=[]`。
  - 判定口径：DOM/listeners/Node 不持续增长、EventSource ≤1、KLine 实例/canvas 不重建、隐藏期间停请求；
    长任务若仅既有 70–74ms 且不随往返增长，记 P2-15 观察项，不判代码失败。
  （历史上有外键残留教训；清理工具已覆盖回测任务/成交/权益目录）
- CTP 真连验收注意交易时段：SimNow 7x24 前置只在 16:00–次日 09:00 服务；
  CFFEX 日盘 9:30–15:15；INE 夜盘 21:00–02:30——**时段不对的失败不能判定为代码错误**
- **真实报单/撤单/成交验收还要求可执行行情**：即便连接/对账 ready，`quality=closed`、`executable=false` 时也不得把真实下单/撤单/成交项记为 PASS；应记录为 `BLOCKED(非交易时段/行情不可执行)`，并单独给出已通过的连接测试、对账/会话 readiness、本地 guard 与预检证据。不能拿本地预检或 mock 冒充真实 CTP 链路。
- **区分“SIM 可验证的真实链路”与“LIVE 专有”**：SIM 与 LIVE 共用 CTP 报单/撤单/回报、执行器、保护单与交易保护出口；真实报单/撤单/成交/平仓、柜台拒单、断线重连、批量撤单中断恢复、策略/保护单触发等原则上都能在 SIM 验证，不要笼统标成 LIVE-only。LIVE 专有只需另验真实资金/生产凭证权限/程序化实盘审批/监管确认与生产券商额度；本地合约挂牌、到期、交易所限价等主数据校验是数据缺口，不是 LIVE 专有，应独立补齐并可在仿真/离线验证。
- **批量撤单中断/重启验证**：仿真中可停网关或阻断交易前置，在挂单仍活动时点批量撤单，确认 API 仅返回 202 且订单保持活动、没有假 `CANCELLED`；恢复网关/网络后等待 outbox 继续处理，订单最终 `CANCELLED`、计数增量正确、无意外持仓，最后恢复暂停模式。停网关/重启与真正前置网络丢包不是同一层故障，报告中必须区分：前者验证 outbox 持久性与重启收敛，后者还要验证 TCP 断链后的重连/对账/在途查询（未做则记 PT3/未验证，不要冒充）。
- **合约主数据验证**：先确认同步成功（CTP+TQ 裸合约代码，不能用 `SHFE.ag2702` 这类带前缀 key）；用真实 API 验证未挂牌（如已摘牌代码）、LIMIT 越涨跌停、LIMIT 手数超过交易所单笔限仓、有效合约正常报单/撤单等路径，并核对 attempts/orders/计数；过期/未上市/不可交易/主数据不可用由定向单测覆盖，必要时用受控测试库造行，不要修改生产主数据来制造状态。
- **真实柜台拒单验证**：在可交易品种上用合法价格、合规手数（不超过 `contract_masters.max_limit_order_volume`，否则会被前置 `CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS` 拦截）但资金不足/其他柜台条件制造拒单，确认 API 入队后被 CTP 拒绝、orders 状态 `REJECTED`、前端 toast+下单面板错误（`BROKER_REJECTED`）并撤回成功提示、`risk_events(BROKER_REJECTED)`/`audit_log(order.broker_rejected)` 可查；本地 guard/占位拒绝不得重复弹。柜台可能不给原因（如 ErrorID=31/空），UI 必须给可读通用下一步，记录原始原因缺失。
- **CTP 断链验证**：可用 `trade_gateway` 网络命名空间的临时 `iptables REJECT` 规则（只针对 CTP 前置 IP，带自动清理）制造真实链路中断；验证断链期间批量撤单 202 不假撤销、恢复后 CANCELLED，以及断链期间人工新单的实际结局（可能入 outbox，超 TTL 转 `ORDER_EXPIRED` 不生成订单并发布手工单过期回执，UI 应撤回成功提示并显示“报单已过期，未送达交易出口”；若恢复在 TTL 内可能重试，必须看 orders/outbox 最终态并明确记录，不把 API 200 当已报柜台）。定向测试还必须覆盖“PUBLISHED 后 ACK 丢失/已有订单行时不得误发 ORDER_EXPIRED（避免误称未报入柜台导致重复下单）”。
- **UI 真实浏览器验收要覆盖状态转换**：除正常首屏外，至少验证切换账号/owner 只读的 loading 与旧数据清空、失败后在弹窗内可读错误、重试/恢复、刷新后的持久状态。已读/未读类状态必须在**刷新、切号、新浏览器会话**三种情况下核对服务端 `acknowledged` 与徽标一致，不能只测当前页面；新事件应重新变未读。手工开仓的异步拒绝要实际触发并断言 toast、面板错误、无订单残留与无重复提示。证据和临时脚本放仓库外证据区，不把计划/手册/截图提交进仓库；检查网络与 API 的实际响应，不能只凭元素存在判 PASS。
- 验收中创建的临时 HTTP 注入接口必须删除

## 测试分层与预算（项目落地）

| 层级 | 内容 | 谁跑 / 何时 |
|---|---|---|
| T0 | 单文件/专项单测 | 实现者，每完成一个点 |
| T1a | 受影响模块组（R1a/R1b/R1c，迁移走 MIG） | 实现者，批次完成时，目标 10–30s |
| T1b | R1 全量（R1a+b+c） | test / 批次门禁一次；不要求实现者每次跑 |
| T2 | 全量 R0 | **批次收口/推送前一次**；不要 backend 和 test 各跑一遍 |
| T3 | 真实 CTP / E2E | test 验收；只验外部不可模拟路径 |
| SIM | 高保真仿真/受控事件 | test 验收；同生产代码路径、真实 PG/Redis/SimNow/浏览器，只替换外部事件/数据；结果记 `PASS(SIM)`，不冒充 `PASS(T3)` |

- 开发（实现者）只跑受影响 T0/T1a；test 只跑本批相关项，不默认全量。
- 全量 R0 仅在批次收口/推送前跑一次；**禁止 R1 + R0 双跑**（R0 已覆盖 R1，双跑是重复劳动）。
- MIG 单独跑（`test.sh mig`），迁移测试不混入 r1a/R1。
- `pyproject.toml` 已配置 `addopts=-q`；需要完整摘要时用 `-o addopts=""`，**不要**再叠加 `-q`。
- 验收证据：命令/退出码、SQL、API JSON、日志、截图/trace；外部阻塞记 BLOCKED/EXEMPT，不判代码失败。
- **PASS(SIM) 口径**：同生产代码路径 + 真实 PG/Redis + 标准 SimNow/真实 CTP 模拟器 + 真实浏览器；只替换外部事件/数据（自然换月、断线、行情状态等），关键不变量/失败路径/清场均有断言和证据。`PASS(SIM)` 算功能验收通过，不冒充 `PASS(T3)`；真实事件/真实 CTP 观察项放 `OBSERVE-*`，不阻塞发布。
- **BLOCKED(EXTERNAL)** 仅用于无法仿真的真实性数据/环境：真实结算单、真实券商双账号、外部终端特有行为、真实资金/法规。
- 命令统一走 `scripts/agent/test.sh`（见 `scripts/agent/README.md`）；脚本只固定执行方式，不改变本节纪律。
- **禁止并行运行两个共享 `ATS_TEST_DATABASE_URL` 的 pytest 套件**；共享测试库会互相污染，产生假失败。
- 前端 E2E 只跑受影响 spec；全量 E2E 留给 test/门禁，不在每次实现后跑。

## 验收鉴权（系统 API 调用）

系统用 **httpOnly cookie 会话**（非 JWT header，前端 JS 读不到 token）。curl 流程：

```bash
# 凭据引用 .env 的 ATS_ADMIN_USER / ATS_ADMIN_PASS（变量清单见 ops.md 凭据地图），不回显
curl -s -c /tmp/ats_cookies.txt -X POST http://127.0.0.1:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d "{\"username\": \"$ATS_ADMIN_USER\", \"password\": \"$ATS_ADMIN_PASS\"}"
# 后续所有请求带 -b /tmp/ats_cookies.txt；会话文件放 /tmp，验收后删除，不进 git/上下文
```

- E2E 一律用播种临时账号（`scripts/test/run_e2e.sh` 自动处理），不走 admin
- **若 `.env` 未配置 `ATS_ADMIN_*`（变量为空导致 401）**：说明当前不需要 admin 级 API 验收——
  改用播种临时账号完成验收，或向主 agent/用户索取现场登录，**不要空凭据重试**
- 普通用户权限类验收：播种临时用户后以其身份登录，不要用 admin 降权模拟
- 鉴权相关回归：改密/重置密码会使旧会话失效（token_version），旧 cookie 401 属预期

## 回归集定义（永久知识，测试集变更时由 test 角色更新本节）

| 代号 | 内容 | 命令 |
|---|---|---|
| `R0` | 后端全量测试（含迁移） | `bash scripts/agent/test.sh r0` |
| `R0f` | 快速全量（全量 − 迁移）：`tests --ignore=tests/persistence`，迁移由 `mig` 覆盖 | `bash scripts/agent/test.sh r0f`（日常 T2 主力） |
| `R1` | 交易相关全量 | `bash scripts/agent/test.sh r1`（= R1a + R1b + R1c；test/门禁跑） |
| `R1a` | 交易核心与账户 | `bash scripts/agent/test.sh r1a`（实现者按改动选跑） |
| `R1b` | 进程与路由 | `bash scripts/agent/test.sh r1b`（实现者按改动选跑） |
| `R1c` | 基础设施与适配器 | `bash scripts/agent/test.sh r1c`（实现者按改动选跑） |
| `R2` | 前端类型检查 + 指定 E2E | `bash scripts/agent/test.sh r2`，再 `bash scripts/agent/test.sh e2e tests/e2e/<spec>.ts` |
| `MIG` | 迁移与降级验证（`persistence/*_migration.py` + 降级测试如 `test_account_scope_downgrade.py`，列表见 `regression-mig.txt`） | `bash scripts/agent/test.sh mig`；另按需做 dev 库 `alembic upgrade head && alembic current`、测试库升级，有 downgrade 则验证 `downgrade -1` 后重新升级 |

- 通过标准：R0/R1 = `0 failed, 0 error`（跳过用例必须列出并说明原因）；R2 = vue-tsc 退出码 0 且指定 E2E 全绿
- **2026-12-31 新增/变更回归登记**：r1a — `tests/application/test_strategy_ownership.py`、`test_sync_contract_master.py`、`test_order_projection.py`、`test_roll_detector.py`、`test_execution.py`、`test_contract_master.py`；r1b — `tests/processes/test_trade_guard.py`、`tests/application/test_dry_run_sample_prices.py`、`test_trade_gateway_broker_reject.py`、`test_trade_gateway_contract_master.py`、`test_trade_gateway_contract_refresh.py`、`test_trade_gateway_resync.py`、`test_trade_gateway_health.py`；r1c — `tests/infrastructure/test_ctp_mapping.py`；mig — `test_contract_master_open_limits_migration.py`、`test_contract_master_visibility_migration.py`。新增交易测试必须同步登记对应 `regression-r1a/b/c.txt`；迁移/降级测试只进 `regression-mig.txt`，不在 R1 重复跑。
- **R1 维护纪律**：新增交易相关测试文件必须同步加入 `scripts/agent/regression-r1a/b/c.txt`
  的对应分组，否则回归是假绿（已踩过）
- **MIG 维护纪律**：`tests/persistence/*_migration.py` 与降级测试（`test_*_downgrade.py`）统一登记在
  `scripts/agent/regression-mig.txt`（glob 全量核对），不留在 r1a；新增迁移/降级测试只进 MIG 列表，避免 R1 里重复跑迁移。
- 真实 CTP 回归（R3）：按 `docs/backlog.md` 或当期项目期文档（若存在）的必测清单执行；SimNow 时段限制见上文，非时段失败不计代码错误
- 安全铁律：`orders`/`trades`/`audit_log` append-only，不得用 SQL 删真实数据"清理"；
  迁移/破坏性数据操作前必须按 `ops.md「备份与恢复」` 备份并验证可恢复；外部终端与 trade_gateway 避免双会话同时下单

## 重复劳动预警

> 2026-11-07 轻量整理：可检验规则已固化到正文「编码约定/巡检清单/视觉规范」；本表只保留尚未固化的案例，已固化条目保留作历史证据，不再作为唯一依据。

| 可能重复做的事 | 结论/别再试 | 日期 |
|---|---|---|
| 手工搭 Windows Playwright | 已容器化 `scripts/test/run_e2e.sh`，勿再搭 | — |
| 用 E2E 断言替代 UI 视觉验收 | 页面/交互批次先跑 `bash scripts/test/ui_audit.sh <任务>` 产真实 Chromium PNG；断言不是截图，ui 未读图不得判 UI PASS | 2026-12-02 |
| E2E 后残留数据 | 清理已覆盖回测任务/成交/权益；新功能记得扩展清理逻辑 | — |
| 非交易时段验收失败就报 bug | 先核对交易所时段（见上），改期复测 | — |
| 按本机时间判断 SimNow 对账/今昨仓 | 7x24 SimNow 的 TradeDate/TradeTime 是虚拟交易日/时间；以柜台字段和 `reconciliation.ok` 为准 | 2026-11-04 |
| 对账 fail-closed 时继续报单验收 | 先确认 `reconciliation.ok=true`；409“快照不可靠”属前置失败，不是被测功能缺陷 | 2026-11-04 |
| 用 nohup/后台跑 R0 长测试 | 容器 bash 超时会连带杀子进程；前台执行并放大 timeout | 2026-11-04 |
| 外部终端不可用时直接判代码失败 | 可用独立 CTP 探针做补拉/清理，但证据标注“探针替代 TickTrader”，不替代 W1-06 判据 | 2026-11-04 |
| 删除临时用户前不恢复 account owner | `trade_accounts.owner_id` FK 级联会删掉交易账号；先恢复 owner 再删用户 | 2026-11-04 |
| 用 `CThostFtdcTradeField.Commission` 做手续费验收 | 该结构无 Commission；W2-07 真实汇总只能 BLOCKED，用资金账户/结算单核对 | 2026-11-05 |
| 只看容器 Up 时间就开测 | 进程启动时间必须晚于源码 mtime；否则旧代码验收 | 2026-11-05 |
| E2E 清理先删用户 | 先清交易数据（账号/保护单/结算）再删用户，避免 FK 级联 | 2026-11-05 |
| 用 `seed_e2e_user.py` 的 `E2E_DELETE=1` 清理临时用户 | 会删除该 actor 的 `audit_log`，与审计 append-only 冲突；需保留审计时改用 SQL 删用户或先归档审计 | 2026-11-06 |
| 删除临时账号/用户后期望结算一起消失 | `settlements.account_id` 是 `ON DELETE SET NULL`，行会保留为孤儿；测试结算必须按 id 显式删除 | 2026-11-06 |
| 显式传 `E2E_USERNAME` 跑 `run_e2e.sh` | 脚本会跳过播种且退出不删除；需要跨命令 API 验收时用同款 seed 脚本自行播种/清理，或让脚本自动生成账号 | 2026-11-06 |
| 提交被 pre-commit 拦下，报 mypy `INTERNAL ERROR` / sqlite `readonly database`，或 `test.sh` 报 `/tmp/ats-agent Permission denied` | 是缓存/日志目录被 **root** 建过（`docker exec -u root` 或 root 跑过 agent）：`.mypy_cache` / `.ruff_cache` / `/tmp/ats-agent`。`sudo chown -R vscode:vscode` 修一次即可，不要 `--no-verify` 跳门禁，也不要当成代码问题 | 2026-11-25 |
| 跑全量 `r0` 报 `TooManyColumnsError: tables can have at most 1600 columns` | 是 `tests/persistence` 迁移用例 teardown 失败后，测试库停在旧 `alembic_version`（如 b014）而表已被 `create_all` 建到 head 形状；`create_all` 只建缺失表、不修正版本，重放迁移链就炸。恢复：`DROP SCHEMA public CASCADE` + `CREATE SCHEMA public` + `alembic upgrade head`；不要逐条手工补列。**B-7 修后（2026-11-26）迁移用例已改跑独立临时库（`autotrade_test_mig_*`，head 模板克隆、跑完 DROP），共享库不再被迁移用例触碰**；本条仅在旧版本代码/手动操作后仍适用 | 2026-11-25 |
| 分不清迁移用例失败是"用例自身失败"还是"库被前序用例污染"（B-7 状态判别） | 看两处：① `SELECT version_num FROM alembic_version` 是否等于 `python -m alembic heads` 的唯一 head——不等即库被污染（中间 stamp）；② `to_regclass('public.strategy_pending_signals')` 非空而 `strategy_pending_signals_archive` 不存在，即被 downgrade 到 B8-A 之前。**污染 = 环境问题不是代码失败**：先按上行恢复共享库到 head 再复判；B-7 修后迁移用例各自跑 `autotrade_test_mig_*` 独立库，共享库理论上不再被污染，若发现 `autotrade_test_mig_*` 残留库说明上轮会话崩溃未清理（下轮会话启动自动清，或手动 `DROP DATABASE ... WITH (FORCE)`）。用例自身失败的判据：独立库上复跑该用例仍红 = 用例/迁移真失败；单跑绿、全量红 = 隔离问题（B-7 修后不应再出现，出现即回报） | 2026-11-26 |
| 看到 bwrap「Creating new namespace failed: Resource temporarily unavailable」就判容器权限不足 | 实际是 `RLIMIT_NPROC`：内核按**宿主侧该 uid 的总进程数**计数（容器内既观测不到也控制不了），固定 64 必然失败——实测容器只有 8 个进程时 `ulimit -u 400` 仍 EAGAIN、500 才通过。已改为 `max(当前用量, 4096, 启动探测下限) + processes`——探测用子进程试 fork，探到本宿主真正可用的最小值（按进程缓存，一次性 125ms），换宿主/上云不会复发；并用 compose `init: true` 防僵尸堆积。**不要**加 `--privileged` 或放宽 seccomp，也不要再用小的绝对值 | 2026-11-25 |
| Playwright 容器生成的截图/视频宿主删不掉 | 容器以 root 写 bind mount；清理走 app 容器 `docker exec ... rm -rf`，不要用宿主普通用户硬删 | 2026-11-06 |
| F-88 运行态只看整列 OI 非零率 | 历史 TDX OI 大量为空；只抽查重启后新写入 ts 行，并确认进程启动晚于源码 mtime | 2026-11-07 |
| 以为 SimNow 账号可并行/可随意起探针 | 318/331 同一投资者，任何新建 worker 登录会踢生产 trade_gateway；先查会话占用，或维护窗口/独立测试账号 | 2026-11-07 |
| TTS/CTP 测试后只停容器不撤单/平仓 | 残留委托/持仓会污染后续验收；必须撤单、平仓、查询确认清场，再停容器 | 2026-11-08 |
| 在日盘用 318（7×24 账号）做真实链路 | 318 前置仅服务 16:00–次日 09:00；09:10 后 4097 不是代码失败；日盘必须用 331 的 30001 | 2026-11-10 |
| 为 signal 探针新建假 SIM 账号连 `127.0.0.1:1` | trade_gateway 会启动 CTP worker 并连续 -11；探针复用现有 active 账号，不创建 CTP 账号 | 2026-11-10 |
| 下单后立刻查订单列表判断是否创建 | 投影有延迟会误判 `order_not_created`；用 `place_order` 返回的 `signal_id` 等订单，成交后立即平仓并核对 | 2026-11-10 |
| 全量 E2E 门禁出现失败就直接判本批代码失败/或只跑定向就宣告通过 | 先按 diff/grep 判归属：批次未改 `frontend/src` 时可能是既有回归（如 `market_bar_source_screenshots` 期望 `TQ 回退` 与实际 `不完整`、`strategy_wizard_create` 涉及 dry-run 同模块）。**必须修复/更新期望后重跑全量取 0 failed**；不能用定向绿替代全量门禁，也不能把同模块改动（如 `strategy_dry_run.py`）说成“与本批无关”而不复核 | 2026-12-05 |
| 混淆 `r0` 与 `r0f` 的发布门禁口径 | `r0` 含 `tests/persistence`/迁移（发布前一次），`r0f` 排除 persistence（实现期定向）；批次 4 用 `r0f`，批次 5 发布门禁用 `r0`。需要单独验迁移才 `test.sh mig`，不重复跑 | 2026-12-05 |
| 真实数据漂移导致既有用例红，就删断言/放宽过门禁 | r0f 偶发 `rb` 多月份/换月 gap/三路对拍漂移是 `data/bars` 真实写入新合约所致，非本批代码失败；正确做法是修正口径（`roll.normalize_contracts` 同 ts 才 fail-closed、`abs(gap)`、动态 `last_event`）后重跑 **r0f 0 failed**，改测试口径需 reviewer 二审非“放宽断言” | 2026-12-05 |
| 拿旧 `r0f` 用例数/耗时基线判断本批是否全绿 | 用例数随批次增长：2026-12-06 B-020 实测 **4313 passed / 458.73s**，旧的 3660/3757 已过期。判据是本次日志 **0 failed/0 error、无 warnings summary**，不是 collected 数对齐；基线表只在用例集变化 >10% 时重测更新 | 2026-12-06 |
| 先跑 `r0f` 再跑 `run_e2e.sh` | `r0f` 的 `create_all` 会建表但不写 `alembic_version`；**G-15 起 `run_e2e.sh` 在迁移前对 `autotrade_test` 精确执行 `DROP SCHEMA public CASCADE; CREATE SCHEMA public` 再 `alembic upgrade head`**，顺序不再受限（仍只允许重置 `autotrade_test`，禁止 `autotrade`/其他库）。详见「隔离 lane 稳定性」 | 2026-12-10 |

## E2E 数据库授权

- **隔离 lane**：固定 `E2E_ALLOW_DB=autotrade_test`（`run_e2e.sh` 自动设置并二次断言库名），
  禁止用开发库 `autotrade` 或任何生产库跑 E2E。
- **真实 lane**：不 seed、不申请测试库写授权；只读真实环境或按真实链路验收规则操作，
  不得复用隔离 lane 的 `E2E_ALLOW_DB` 口径去写库。
- `E2E_USERNAME` 必须 `e2e_` 前缀；口令由 `run_e2e.sh` 生成或显式提供，不打印、不进 argv。
