# 项目工作流卡（AutoTradeSystem）

> 通用协议**在仓库内自足**：`docs/agents/{orchestrator,reviewer,architect,test,product}.md`
> 即完整角色契约，任何 AI 工具直接读仓库即可开工，**不依赖本机工具配置**。
> `.opencode/agents/*.md` 与 `~/.config/opencode/agents/*.md` 只是可再生的薄壳
> （frontmatter + 一句“开工先读角色卡”），换工具时丢弃无损失，**不作为协议真相源**。
> 本文只写**本项目落地差异**：任务分级、角色触发、批次门禁、测试预算、文档生命周期、token 纪律。
> 待办/阻塞见 `docs/backlog.md`。

## 1. 任务分级与流水线

| 类型 | 触发示例 | 流水线 | 必须产物 | 可跳过 |
|---|---|---|---|---|
| 新需求 / 大改 | 新页面、跨模块契约、DB migration、新子系统、交易状态机/资金/持仓改动 | product → architect（大改）→ ui（涉及页面）→ backend/frontend → reviewer → test → product | 需求+验收标准、设计页、UI 方案、实现、评审结论、验收证据、进度 | 小改跳 architect；纯行为修复跳 ui |
| Bug / 小修 | 单点错误、展示/接口修复 | backend/frontend → reviewer（高风险才强制）→ test | 修复说明、针对性测试、验收证据 | architect/ui；低风险可跳 reviewer |
| 运维 / 故障 | 部署、巡检、CTP 会话、迁移执行 | ops → [backend/frontend] → test 回归 | 时间线、根因、处置、回归结论 | product/architect/ui |
| 咨询 / 评估 | 方案评估、只读调研 | 只读角色或主控 | 结论+证据+风险+建议 | 实现/评审 |

**域路由 preflight（G-08 后强制，所有实现任务）：**

1. 开工先查 `AGENTS.md`「业务域路由」与 `backend/.module-boundaries.toml`，明确本任务属于哪个域。
2. 单域：只改 `application/<domain>/`，跨域只走包根 public 或 `common/` 端口；以域实体为契约的端口在 `trading/domain/ports.py`；禁止 import 对方子模块/私有函数/ORM。
3. 新域/新公开契约：先回 architect 出 ADR/设计页并登记映射；未登记不得写业务。
4. 无法判断归属：停止实现，回 architect；不得“先放 application 根/旧路径”或加兼容 shim。
5. 提交前必须通过 `domain_registry.py check`、`module_boundaries.py check` 与 `lint-imports`；域/层/包/public 不一致、未映射/跨域/向上/新增环一律失败。
   依赖方向硬约束：`domain → kernel` 单向，`common/` 不得 import 任何 `trading.*`（G-11 `kernel-purity`）。

**触发条件（本项目）：**

- **architect 必须启用**：跨模块/跨角色契约、DB migration、新子系统、交易状态机/资金/持仓/
  对账/回填/保护单语义改动、预计改动跨 3 个以上模块。
- **ui 必须启用**：新页面、布局/信息层级变化、视觉规范变更；纯数据/行为修复可跳过。
  设计已通过不等于实现签收：涉及 UI 的批次，ui 必须在批次门禁前对实现做视觉/交互验收；
  已有批准设计时不必重出完整设计稿，但必须给出「符合/部分符合/不符合 + 偏差清单 + 是否签收」。
  弹窗类改动要列全弹窗清单逐个核对，不能抽查一两个。
  UI 复审最多 2 轮：第一轮全量，第二轮只复验 delta；P2 记录不阻塞，P1 未清升级用户；
  test 的运行时复验是独立第二层，发现 UI 漏项时只修该 delta，不重审全站。
- **reviewer 必须启用**：资金/持仓/订单/对账/回填/保护单/migration/auth/多账号隔离。
  实现者自测**不能**替代独立 review；reviewer 只审本批 diff，不做全量复审。
- **product 必须启用**：新需求、验收标准变化、里程碑收尾；纯 bug 修复可不走 product。

## 2. 角色交付物（交接单）

| 角色 | 交付物 | 不做什么 |
|---|---|---|
| product | 需求说明、可执行验收标准、非目标、进度内容 | 不写实现代码/设计页 |
| architect | 设计页：不变量、影响面、失败路径、批次、验收标准 | 不写业务代码 |
| ui | 页面方案、交互/状态设计、视觉验收标准 | 不写代码、不发明接口 |
| backend/frontend | 实现、针对性测试、影响面说明、文档影响（updated/no-change） | 不自评替代 reviewer、不擅自 commit/push |
| reviewer | 分级问题清单、通过/不通过结论、行为契约/文档影响检查 | 不修代码、不做全量复审 |
| test | PASS/FAIL/SKIP/BLOCKED/EXEMPT + 证据 | 不修代码；探针/清理仅限验收边界 |
| ops | 部署/巡检/故障时间线、根因、处置、回归 | 不改业务代码（需修复回报主 agent） |
| 主控 | 派发、范围控制、验收汇总、文档 apply | 不写业务代码/设计页/验收标准 |

## 3. 派发模板（每个任务必须带）

1. 目标 + 非目标
2. 涉及文件/模块（禁止顺手扩大）
3. 验收标准（可执行；含证据要求）
4. 必读文档：项目根 `AGENTS.md` + 角色 md + 对应 feature 行为契约（`docs/features/README.md` 索引；只读指定小节，不全文读）
5. 测试预算：T0/T1/T2/T3 哪几层（见第 5 节）
6. 是否需要 reviewer（高风险强制）
7. 停止/升级条件（需要用户决策、外部阻塞、连续两轮失败）
8. 输出格式（精简，禁止复述背景；必须含 `文档影响：updated <path>` 或 `no-change <原因>`）
9. commit/push 授权（默认不 commit/push，除非用户明确要求）
10. UI 批次：测试指令必须包含 `bash scripts/test/ui_audit.sh <任务名>`、截图目录与“ui 读 PNG 判定”；
    E2E 断言不能替代 UI 截图签收（见 §4 批次门禁）。
11. 大需求/多批：能力矩阵 + 跨批接缝测试清单、批次硬时间盒/checkpoint、真实 smoke 前移（见 §4.1）。
12. commit 粒度：获得本地 commit 授权时每批绿灯即 commit；不把多批/20+ 文件堆到最后（见 §10）。

## 4. 批次契约与退出准则

- 高风险批次实现前先写 1 页设计：不变量、影响面、失败路径、验收矩阵。
- 只改本批范围；P1/P2 记录，不带入下一批。
- 每批最多 2 轮修复；第 2 轮后只修 P0 阻塞，其余记录并汇报。
- P0 跳过必须用户书面同意；外部依赖不可得记 BLOCKED/EXEMPT，不判代码失败。
- 批次门禁：reviewer 通过（高风险）+ test 通过 + ui 签收（涉及 UI 的批次）+ 无 P0 回归 + 证据落盘 + `docs_check` 通过 + 文档影响回执完整。
- **知识回写门禁**：本批若发现文档与实际行为冲突（数字过期、路径失效、规则与代码不一致），
  必须在回报中标注冲突点，并由主控在对应角色卡/feature 契约新增/更新条目、给出文件路径。
  行为/边界/失败语义变化必须同批更新对应 `docs/features/*.md`；仅实现细节变化则回报 `文档影响：no-change <原因>`。
  核对方式：`git diff` 是否包含目标 md 的改动 + 回报文本。**缺回写则批次只能记 `PARTIAL`**，不能判 DONE。
- **关闭项状态引用清理**：编号项关闭/状态变化时，按 §7.3 更新唯一状态账本并用 `grep` 清理角色卡/领域文档中的旧当前态；未同步同样按知识回写门禁失败处理。
- UI 影响默认按变更面判定：改动 `frontend/src/views`、`components`、样式、用户可见文案/交互
  即为 `REQUIRED`；只有 ui 书面判定“无视觉/交互变化”才可 `SKIP`。frontend reviewer 与 E2E
  不能替代 ui 签收；缺 ui 证据时批次状态只能是 `PARTIAL`，不能 DONE。
- **UI 截图证据**：涉及页面的批次，主控/test 先跑 `bash scripts/test/ui_audit.sh <任务名>`，
  ui 读取输出目录 PNG 后判定；E2E 断言不是视觉截图，不能替代 ui 签收。
- 范围失控熔断：同一目标第 3 轮仍未收敛、改动文件数/耗时明显翻倍 → 停实现，回 architect
  重划批次；不要在失控状态继续硬改。

- **旧代码清理（死代码）**：改造/重构必须在同一变更内删除被替换的旧实现（函数/类/路由/DTO/store/component/type/test/imports），禁止新旧并行、注释保留或“以后再说”；兼容层必须经用户/产品批准，写明移除条件与期限。
- **批次门禁增加死代码检查**：后端 `ruff check` + `mypy`；前端 `vue-tsc`；引入 `vulture`/`knip` 后纳入门禁；reviewer 检查旧调用点/旧路由/旧 DTO 是否删除。
- **前端 feature 边界门禁（G-12）**：前端改动跑 `bash scripts/quality/ratchet.sh frontend`；
  其中 `frontend_boundaries.py check` 校验 feature map、跨 feature 只经 `index.ts`、
  shared 不依赖 feature、router 只 import feature 公开出口、未归类/新增边/环。
  `views/` 只留应用壳（Login/Setup/Password/NotFound）；业务页面落 `features/<feature>/`。
  规则与 baseline 见 `docs/agents/frontend.md`「feature 边界」。

- **F 清单冻结**：开批前由 product 选定本批 F-ID（P0/P1），写入 backlog 批次表；本批只修清单内问题。
- **新发现处理**：修复/评审中发现新问题标 `NEXT-BATCH`，不扩展本批；只有 P0（资金/数据/安全）可中断本批，由主控决定。
- **闭环门禁**：每条 F 必须有根因、复现、修复 commit、定向回归测试/证据、复核结论；缺一不得关闭。
- **关闭状态**：OPEN / REPRODUCED / FIXING / FIXED_PENDING_VERIFY / CLOSED / EXEMPT / BLOCKED / ACCEPTED；EXEMPT/BLOCKED/ACCEPTED 必须写原因、负责人、复核/到期条件。
- **发现查重与分流**：新增事项前先查 git 历史/backend/data/acceptance、`backlog.md`、角色卡预警；同一根因合并，不重复编号。行为缺陷→F；工程治理→G；测试基建→G/T；设计取舍→设计页。一个事项只保留一个 canonical 位置，其余只链接不复述。
- **关闭证据**：CLOSED 必须有 commit + 回归证据 + reviewer 复核；历史证据查 git 历史/`backend/data/acceptance`，不维护独立关闭账本。

### 4.1 大需求分片、接缝与批次节奏（永久规则）

> 适用于大需求、跨批并行与跨模块契约；目标是更早暴露真实问题、减少返工和最后一次集中验证。

- **最小纵向切片优先**：大需求先交付一条最小但真实可运行的纵向切片（契约/policy → 真实数据预览或短窗真实回测 → 最小实例/worker → 最小 UI），先验证真实数据、worker、迁移与重启链路，再铺模板、全量 UI 与全部边界；不得先横向铺满所有分支、最后才第一次联调真实链路。
- **先冻结能力矩阵 + 跨批接缝契约测试**：多批并行/分批实现前，architect 与 test 先列出能力矩阵（如来源 × 创建方式 × 回测 × 模板限制）与跨批接缝（如日/夜盘与 21:00 边界、staged/pending/重入、历史失败分类、apply 重试、SDK staged 视图、配额截取），写清每项由哪批实现、哪条测试/真实证据覆盖。每批合并前必跑相关接缝测试，禁止各批只测自己那一半、把接缝留到最后。
- **reviewer 中点 + 末次短审**：长批次或多批并行不只做最后一次全量审；在切片/接缝落地时先做中点短审（只查本段 diff 与跨批接口），批次门禁再做末次短审；中点短审不扩成开放扫描。
- **批次硬时间盒 + checkpoint**：每批设硬时间盒（建议 45–60 分钟）；到点或阶段完成时由主控在 checkpoint 决定收口、切范围或重排，不得让单个实现会话无限拉长。作者迭代只跑 T0/T1a，不跑完整 r1a/r1b/R0；完整门禁只在批次冻结后由 test/主控跑一次（§5）。
- **真实环境 smoke 前移**：每批落地后尽早做最小真实 smoke（真实 API 预览/创建、worker、迁移、重启受影响容器，含 `strategy_validation`），再跑短窗真实回测，最后才上全量主窗口/全量 UI；不要等全部 UI 完成才第一次验证真实链路。
- **稳定态取证与先冻结文案/清单**：截图/取证必须等 UI 稳定后再拍（主题过渡至少等 0.3s、双 rAF + 等待，避免动画/懒加载/布局未稳）；UI 文案与能力清单先冻结，先审代表性状态，再补全量截图清单。

## 5. 测试分层与预算

| 层级 | 内容 | 谁跑 / 何时 |
|---|---|---|
| T0 | 单文件/专项单测 | 实现者，每完成一个点 |
| T1a | 受影响模块组（R1a/R1b/R1c） | 实现者批次完成时；耗时基线见 `test.md`「预算基线」实测表，回归集变更后重测 |
| T1b | R1 全量（R1a+b+c） | test / 批次门禁一次；实现者不每次跑 |
| T2 | 全量 R0 | **提交前/批次门禁一次**：默认 `r0f`；`mig` 仅当本批 diff 命中 `backend/migrations/**` 或 `backend/src/**/persistence/**` 时随门禁跑；`r0` 仅发布前核对。不要 backend 和 test 各跑一遍 |
| T3 | 真实 CTP / E2E | test 验收；只验外部不可模拟路径 |

- 后端实现者跑 T0+受影响文件；test 跑 T1b+T3；T2 只在门禁/提交前跑一次。
- **硬规则：代码迭代期禁止运行完整 r1a/r1b/R0。**
  每改一版只跑本次改动命中的测试文件（T0/T1a）；reviewer 提出问题后的修复也只跑定向。
- 只有**本批代码冻结、不再预期改动**后，才跑一次完整 r1a/r1b（T1b）；提交/推送前再跑一次 R0。
- 同一批次内多个子任务（A/B/C/D）不得各自跑 r1a/r1b；batch gate 一次即可。
- **开工先过门禁预检（先拆测试/复用 helper）**：写测试前先看 `ruff check`/`ruff format --check`、`ratchet.sh` 基线、file-size（测试文件 ≤800 行）、`test-helpers` 重名/重复与 noqa/naming 规则；新增测试先按模块拆文件、复用既有 helper/fixture，避免最后因体积/重复/门禁返工。
- 派发模板必须写“测试预算：T0/T1a 定向，禁止 r1a/r1b”，除非任务就是批次门禁。
- 高风险 review 最多 2 轮；第 2 轮后仍有 P0，停止实现并升级，不允许继续“改一版全跑一遍”。
- **测试预算按阶段收敛**：实现阶段跑窄（T0/受影响文件）→ 批次门禁跑全组一次 → 提交/推送跑 R0 一次。
- **耗时基线由测量产生，不写拍脑袋的目标值**：T1a 单组耗时以 `test.md`「预算基线」表的实测秒数为准，
  每行含测量日期与复核命令；回归集文件数变化超过 10% 时重测并更新。
  禁止为对齐某个数字删/跳过测试；数字与实测不符时先怀疑数字。
- 高风险改动靠 reviewer 独立审一次，不靠每个子任务重复全量测试。
- 禁止并行运行两个共享 `ATS_TEST_DATABASE_URL` 的 pytest 套件。
- 前端 E2E 只跑受影响 spec；全量 E2E 留 test/门禁。
- **E2E 双 lane（2026-11-20）**：普通前端 E2E 默认走隔离 lane
  `scripts/test/run_e2e.sh`（`autotrade_test` + `frontend_e2e`，排除 `@real-feed`/`@ctp`）；
  真实行情/CTP 用例走真实 lane `scripts/test/run_e2e_real.sh`（显式
  `E2E_ALLOW_PRODUCTION=1` + `E2E_BASE_URL`，只跑 `@real-feed`/`@ctp`，不 seed 测试库）。
  真实环境依赖不得硬塞隔离栈；标签约定与命令细节以 `docs/agents/test.md` 为准。
  E2E 保持批次门禁/T3 手动 lane，不接入基础 CI `.github/workflows/ci.yml`。
- **门禁分层（fail-closed）**：`pre-commit` 只查 staged 命中文件，必需工具/脚本缺失或检查失败一律非 0
  （UNC/跨文件系统直接失败并提示用 WSL git），后端同时跑 `ruff check` + `ruff format --check`（版本须匹配
  `backend/pyproject.toml` 固定的 `ruff==0.17.8`）；`pre-push` 为本地完整门禁（后端先跑 CI 等价的
  `ruff check backend/`、`ruff check scripts/quality .devcontainer --config backend/pyproject.toml`、
  `ruff format --check backend/`，再跑全量 pytest 强制 `DATABASE_URL` 指向 `*_test` 测试库、校验
  `REDIS_URL`、拦截 `warnings summary`（`-o addopts='' -q`）+ `mypy --warn-unused-ignores src` +
  `ratchet.sh backend`；前端 `ratchet.sh frontend` + `npm run quality` +
  `npx vue-tsc -b` + `npm test` + `npm run build`），容器/测试库/依赖缺失非 0 并给出修复提示；
  CI `.github/workflows/ci.yml` 为权威（backend/frontend ratchet、build、frontend 与 root lockfile
  `npm audit` 目标 0；workflow/服务 `TZ=Asia/Shanghai`，backend job 带 postgres/redis services 并注入
  `*_test` 测试库/Redis 环境，pytest 前断言数据库会话时区、捕获日志拦截 `warnings summary`）。
  细节见 `docs/agents/quality-baseline.md` 与 `scripts/quality/README.md`。
- **E2E 文件命名门禁**：`frontend/tests/e2e/*.spec.ts` 用页面/功能语义命名，
  禁止批次号/需求号前缀（`b7_`/`b8_`/`f80_`/`f_iu_`/`iu2_`/`ui_iu_`/`u15_`/`s02_` 等）；
  新增 spec 必须通过 `backend/tests/processes/test_e2e_file_naming.py`（R1b 回归），
  失败时重命名为语义名，不得豁免。规范细节见 `docs/agents/frontend.md` §2 第 5 条。
- `pyproject.toml` 已配置 `addopts=-q`；需要完整摘要时用 `-o addopts=""`，不要再叠加 `-q`。
- 回归集 R0/R1/R2/MIG 的权威定义在 `docs/agents/test.md`；新增交易测试必须同步 R1。

## 6. 验收与阻塞

- 判定只有：PASS / FAIL / SKIP / BLOCKED / EXEMPT。
- 每条必须有证据：命令/退出码、SQL、API JSON、日志、截图/trace；禁止“看起来正常”。
- 外部阻塞（CTP 时段/前置不可用/结算单不可得/外部终端不可用）记 BLOCKED 或 EXEMPT，
  不判代码失败；P0 跳过必须用户书面同意。
- 修复后重跑本项 + 受影响回归；不得只跑一个单测就宣告通过。
- 验收证据目录：`backend/data/acceptance/...`（gitignore，不入库）。
- **F 级验收**：test 必须跑该 F 的定向回归 + 受影响回归；reviewer 只复核本批 F + diff，不做开放扫描；新发现进 NEXT-BATCH。
- **E2E 证据按 lane 归类**：隔离 lane（`run_e2e.sh`）证据只覆盖可隔离路径；真实行情/CTP
  必须由真实 lane（`run_e2e_real.sh`）或真实链路验收提供证据，不得拿隔离 E2E 冒充。
  直接 `npx playwright test` 打生产属于绕过，Playwright guard 会拒绝；确需真实环境必须
  显式 `E2E_ALLOW_PRODUCTION=1` 并走真实 lane，且用例必须带 `@real-feed`/`@ctp` 标签。
- **Warning 零容忍**：测试输出不得有 `warnings summary`；项目内能修的修掉，第三方不可修的
  按 `test.md` 在 `pyproject.toml` 定向过滤并注明原因。

### 6.1 验收基线与变更控制

验收开始时冻结一份基线，后续变更只更新 active 项，不复制旧版本、不追加按日期历史流水：

- **baseline**：`baseline-id`、`commit`、`frozen` 日期、当前 active 验收项。
- **active 项**：每条含状态（PASS/FAIL/BLOCKED/EXEMPT/SUPERSEDED）、证据路径、owner。
- **单一真相源**：当前发布期需求状态只在 `docs/features/requirements/current.md` 维护；
  稳定入口 `docs/features/requirements/README.md`；git 历史/backend/data/acceptance 降级为历史账本，
  backlog 只放未完成/阻塞；product.md 只放阶段与优先级；不要多处重复 DONE。
- **需求原子化**：场景/批次 DONE 不能代表子需求 DONE；矩阵按叶子需求判定。
  DONE 必须有代码入口、测试、真实页面路径、截图/E2E；E2E-MOCK 最高只能
  `IMPLEMENTED_UNVERIFIED`。实现者不能自宣完成，test 验收后才能 `VERIFIED_DONE`。
- **矩阵生命周期**：`current.md` 冻结后只做 delta；新问题进 delta/backlog，
  新需求新 ID/版本；不因单条发现重写全量矩阵。发布结束归档到 `requirements/archive/`。
- **变更分类**（先分类再动手）：
  1. 实现缺陷 → 回派实现角色，不改验收标准，只补回归用例。
  2. 验收标准缺陷 → product 更新标准版本，test 重验受影响项。
  3. 需求变更 → product 记录原因、影响项、重验清单，用户确认后执行。
  4. UX 摩擦 → 进 `backlog.md` U-xx，不塞进验收标准。
- **Product gate（开批前分类）**：需求语义、用户可见行为、优先级、验收标准变化 → product 先产出需求说明/验收标准/影响项，用户确认后才允许实现；主控不得把语义决策直接写进设计/backlog 代替 product。实现缺陷、纯技术基建不走 product。
- **替换不追加**：收到用户决策后直接替换 active 行/删除过期待办，不追加“又一条状态”；仅被替代需求保留 `SUPERSEDED`，历史靠 git；同一事实在 product/inventory/backlog/baseline 必须同源。
- **变更记录**：需求/验收标准变更直接替换 active 行，必要时在 commit 说明中写影响项与重验结果；
  不在工作文档追加按日期 delta 流水；仅被替代项保留 `SUPERSEDED`，历史查 git。
- **冻结窗口**：验收后期只接受 P0 修复；其他改动进 backlog，不混入当前验收。

### 6.2 影响矩阵与基线回归

- 每次改动必须给出影响矩阵：`文件 → 模块 → 验收项 → 回归集（R0/R1/R2/T3）`。
- 验收开始时记录已通过项的命令、退出码、证据路径、commit；后续改动按矩阵重跑。
- 基线项失败立即回派；不得只跑新增项就宣告通过。
- reviewer 检查影响矩阵是否漏项；test 按矩阵执行，复用已有证据但必须覆盖变更面。

### 6.3 召回兜底与漏报复盘

模型 review 是第二道防线，不是唯一闸门；高风险问题用可执行检查和独立视角兜底：

- reviewer 首轮必须声明「未覆盖范围/存疑项」；主控把未覆盖项转成 test 项或 backlog。
- 复审最多 2 轮；第 3 轮不再由同一 reviewer 重复审同一 diff，改派 architect（不变量/契约）
  或 test（反向验收/真实环境）独立复核，主控汇总后决定是否升级用户。
- 高风险批次（资金/订单/对账/权限/数据迁移）必须有：设计页不变量逐条核对 +
  自动化回归 + 真实环境/失败注入（断网、重启、并发、时段边界）；必要时用属性测试/
  变异测试。
- **漏报复盘**：验收结束记录 review 漏报与 test 漏报；每条只允许落成三种动作：
  新增测试、新增验收项、新增 reviewer 检查项。不写"下次注意"。

### 6.4 知识提炼与文档收敛

验收闭环后 24 小时内完成提炼；过程记录不默认进 agent 上下文：

| 内容 | 归宿 | 是否常驻上下文 |
|---|---|---|
| 会重复踩的坑 | 角色卡「重复劳动预警」一行 | 是（L1） |
| 新行为/契约 | 子系统地图/角色卡 | 是（L1/L2） |
| 新回归场景 | R1/R2 测试集 | 否（运行时） |
| 重大决策 | `product.md` 重大架构决策 | 是（L2） |
| 未完成/阻塞 | `backlog.md` | 是（L2） |
| 策略研究假设/预注册/结论/限制 | `docs/research/<topic>.md`（全部尝试/聚合指标/限制）；当前阻塞入 `backlog.md §5`；脚本/大产物不入库 | 按需（研究/策略任务，L2） |
| 一次性过程/时间线/中间设计 | 删除工作副本，git 保留 | 否（L3，按需考古） |

验收证据按日期/任务归档在 `backend/data/acceptance/`，只保留路径与结论，不把长日志喂给
agent。历史记录默认不读；需要追溯时按 `§9 跨会话考古` 的关键词检索。

## 7. 文档生命周期

### 7.1 文档分层与单一真相源

| 类型 | 权威位置 | 只写 | 不写 |
|---|---|---|---|
| 规范/契约 | `AGENTS.md`、`docs/agents/*.md`、`docs/features/*.md`（领域规则） | 永久规则、不变量、失败语义、稳定入口 | 当前状态、历史快照、行号/计数 |
| 状态账本 | `docs/backlog.md`（工程/问题 ID）；`docs/features/requirements/current.md`（需求级状态） | 当前 OPEN/PARTIAL/BLOCKED/DONE/CLOSED、owner、证据；同一 ID 只在一处记当前状态，另一方链接 | 长期规则、完整事故经过 |
| 操作/运行手册 | `docs/agents/ops.md` 等角色卡 | 命令、恢复流程、永久预警 | 当前进度、已解除旧状态 |
| 历史/证据 | git 历史、`backend/data/acceptance/`、feature 历史注记 | 已发生事实、日期、证据路径 | 未标日期的“当前/仍” |
| 研究知识 | `docs/research/*.md` | 预注册、假设/规则、全部尝试结果、统计/成本/集中度限制、复现口径与证据来源 | 当前 OPEN/BLOCKED 状态（只写 `backlog.md §5`）、功能行为契约、脚本/大产物清单 |

- **一个事实只有一个 canonical 位置**：角色卡与 feature 文档只链接状态账本，不复制当前状态。
- **状态与规则分离**：角色卡/领域契约不写“当前仍运行旧代码/未部署/待验证”等当前态；需要保留的历史事件统一写 `[历史 YYYY-MM-DD，已解除，见 <canonical>]`。
- **稳定锚点**：文档引用文件、符号、测试名、脚本入口，不把行号、容器 Up 天数、临时数字统计当作永久事实；运行态只保留结论和核验方法。
- **归属**：product 维护状态账本/需求状态；architect 维护跨模块契约/决策；backend/frontend/ui/ops/test 维护各自领域规则与操作卡；主控负责 apply 与跨文件同步。
- **变更类型决定文档动作**：只改实现不改行为 → 不更新契约；改行为/边界/失败语义 → 同一 commit 更新领域契约与测试；改决策 → git commit/ADR 记录 why；项目期设计页闭环后删除。

### 7.2 生命周期与脚本

- **永久文档**：`AGENTS.md`、`workflow.md`、各角色 md、`product.md`、`backlog.md`。
- **项目期文档**：`acceptance-<主题>.md`、`wave<N>-execution.md`。闭环后由 product/主控
  把通用规则提炼到永久文档，再删除；git 历史保留。
- 角色 md 只写项目级内容；通用协议不复制，引用全局 agent md。
- 重复劳动预警：追加前查重；同一坑重复两次 → 优先脚本化/升级为规则，不再只加一行。
- **知识分层**：可检验规则进角色卡规范节；具体踩坑故事进预警表；同类案例重复 2–3 次后升级为规则，案例精简为证据。
- 每个里程碑由 product 清理失效预警（已修复的坑、已解除的限制），避免表只增不减。
- 脚本生命周期：新增脚本按 `scripts/README.md` 的决策树放置并登记；一次性脚本标注
  `oneoff`，闭环后删除或归档；迁移/重命名前先 grep Dockerfile、`maintenance.py`、
  `scripts/test/run_e2e.sh` 和文档引用。
- 脚本路径迁移属于代码变更；涉及运行中进程容器时，代码引用由实现角色同步，
  **容器重启与运行态验证派 ops**，实现角色不直接操作容器。

### 7.3 关闭项同步门禁（强制）

任何编号项（E/F/B/G/P2/D/U 等）关闭或状态改变时，必须与代码/测试同批完成：

1. 先更新 `docs/backlog.md` 的 canonical 状态行；需求级状态同步 `docs/features/requirements/current.md`。
2. `grep -RIn "<ID>" docs/` 检查角色卡、feature、product、inventory 中旧状态。
3. 角色卡/领域文档删除“当前仍/未部署/旧代码/待验证”等当前态，或改成带日期的历史已解除说明并链接 canonical。
4. 历史事故只留在历史/证据或作为「历史案例/重复劳动预警」，不写回当前规则。
5. 运行 `python3 scripts/quality/docs_check.py check`；同批提交；未同步旧状态视为门禁失败，批次只能记 `PARTIAL`。

> 不靠定期全量巡检：状态只维护账本一次，契约随行为同批更新，关闭项用 grep 同步。

### 7.4 历史摘要清理与维护

- **默认删除**：角色卡、状态账本、领域契约中的按日期进度流水/旧验收摘要不再保留；需要追溯时查 git 提交历史与 `backend/data/acceptance/`，不另建历史档案副本。
- **只留三类内容**：永久规则/决策（提炼到对应规范节）、当前未决状态（唯一账本）、稳定入口与证据路径；已结束的过程细节不进入常驻上下文。
- **替换而非追加**：当前阶段摘要、需求 active 行、backlog 状态直接替换旧值；禁止追加“又一条状态/变更记录/历史总结”。
- **各文档边界**：`product.md` 只留当前快照（无里程碑流水表）；`backlog.md` 只留 OPEN/PARTIAL/BLOCKED/DEFERRED/EXEMPT 与触发条件，DONE 移出；`requirements/current.md` 只留冻结矩阵与 active 状态，不保留历史 delta 表；`docs/features/*.md` 只留行为契约与已知限制；角色卡只留规则、操作与预警。
- **一次性清理顺序**：先把仍有效的规则提炼到对应规范节 → 删除历史摘要/旧日期流水 → 更新引用与状态账本 → 同批 commit 说明清理范围；不保留“旧文档备份”。
- **触发时机**：任务关闭、里程碑收口或修改某文档时顺手清理该文档历史摘要；不设定定期全量维护。
- **建议**：历史里程碑只写一句结论到当前快照或 commit，不把测试数量、容器 Up 天数、过程命令作为永久事实。

### 7.5 文档变更自检（提交前）

修改或新增文档前按此清单检查：

- [ ] 新增内容是**永久规则/当前未决/稳定入口**之一；不是按日期历史流水或过程细节？
- [ ] 当前状态只写在 `backlog.md` / `requirements/current.md` 唯一账本；角色卡与领域文档只链接，不复制？
- [ ] 用替换更新旧值，而不是追加“又一条状态/变更记录/历史总结”？
- [ ] 关闭/状态变化已更新唯一账本，`grep -RIn "<ID>" docs/` 已清理旧当前态，DONE 已移出 backlog？
- [ ] 历史中仍有效的规则已提炼到规范节；历史摘要已删除（不新建归档副本）？
- [ ] 未把行号、容器 Up 天数、临时统计、过程测试数量写成永久事实？
- [ ] 引用的文件/脚本/章节/编号存在；`python3 scripts/quality/docs_check.py check` 与 `git diff --check` 通过；文档与实现同批提交？husky pre-commit 在 staged 含 `docs/` 或 `AGENTS.md` 时自动跑 `docs_check`，纯代码提交不强制改文档。

> 目标：文档只保留可长期复用的规则、当前未决状态和稳定入口；历史由 git 与 `backend/data/acceptance/` 保存，避免周期性大扫除。

## 8. Token 纪律

- 只读派发指令指定的小节/文件，不全文读项目期文档。
- reviewer 只审本批 diff + 上轮闭环，不做全量复审。
- test 复用已有证据，不重复跑已通过的全量项。
- 主控派发引用文档路径与编号，不粘贴整段历史。
- 每轮汇报只写：做了什么、验证结果、遗留风险、下一步。

### 8.1 子 agent 执行纪律（所有角色，不降低推理强度）

> 目标：减少无效轮次、重复上下文与冗余输出；不改变推理强度和质量门槛。
> 配置层已为子 agent 设置 `steps` 熔断与 `task: deny`（禁止嵌套派发）。

1. **工具并行**：同一轮内并行发起无依赖的工具调用（读多个文件、跑多条独立命令）；
   禁止"读一点→等一轮→再读一点"的碎片化。
2. **批量命令**：优先用 `scripts/agent/` 的固定入口（`test.sh` / `logs.sh` / `evidence.sh`）；
   一次跑完一组有依赖的命令，不拆成多次往返。
3. **按需读文件**：先 grep/glob 定位，再 read 指定 offset/limit；超过约 20KB 的源文件
   不全文读；禁止为"了解全貌"通读大文件。
4. **长输出截断**：统一用 `scripts/agent/logs.sh` / `test.sh`（完整日志自动落
   `/tmp/ats-agent/`，只回显尾部）；手工命令也要把完整日志写 `/tmp/*.log`，上下文只保留
   `tail -n 50` 或关键行；禁止把完整构建/测试日志贴进上下文。
5. **证据落盘**：详细报告与证据写文件（如 `backend/data/acceptance/`），回报只写结论、
   证据路径、风险、下一步，总长 ≤ 300 字。
6. **增量编辑**：改文件用 edit/patch，不整文件重写；生成文档优先追加或局部替换。
7. **不重复验证**：不重跑已通过的测试；复用已有证据；T2 全量只在批次门禁跑一次。
8. **会话生命周期**：一个子 agent 会话只做一件事，完成即止；同一任务的修复/复审由主控
   用 `task_id` 复用会话；新任务、跨天、上下文明显过长时新开；主控一个会话处理一个批次。
9. **交接单**：主控派发复杂任务时提供相关文件清单、已知约束、上次结论；子 agent 不从头探索。
10. **禁止嵌套派发**：子 agent 不得再开子 agent；达到 `steps` 上限时按系统提示输出
    已完成/剩余任务清单，由主控续派。
11. **禁止静默长等与重复全量验证**：等待长任务时先做独立可推进工作或设 checkpoint；不静默空等，不把“再跑一遍全量”作为迭代手段；只有批次冻结后按 §5 跑一次 T1b/T2，复用已有证据。
12. **checkpoint 纪律**：达到硬时间盒/自检点时按「已完成 / 未完成 / 阻塞 / 下一步」简报；超出时间盒由主控决定切范围/重排，不无限续跑（§4.1）。

### 8.2 推理强度分级（实验，2026-11-06 起）

> 实验假设：max → high 不降低质量；执行/文档/巡检类 high → low 仍可维持质量。
> 实验期 2 周或 20 个任务，结束时由 product 根据任务账本固化或回滚。

外部证据（2026-10/11 检索）：

- 《The Reasoning Tax》(arXiv:2608.26235)：高 effort 系统性收益递减，甚至降低准确率；
  任务结构比名义难度更能预测推理效率。
- 《When More Thinking Hurts》(ACL 2026 Findings)：边际收益在高预算转负，简单任务更易
  overthinking；中等预算可保持精度并显著省算力。
- 《What Effort Level Should I Choose?》(arXiv:2610.34491)：高 effort 不保证保留低 effort
  已解决的任务；简单任务高 effort 成本可达 42×，且会改变 agent 的验证/重读行为。
- DeepSeek V4.1 Flash 基准（VulcanBench，23 任务 × 3 档）：combined 88.65(low) /
  88.61(high) / 88.36(max)，pass@1 21/23 / 20/23 / 20/23，差异在标准误内。
- 《Reasoning effort, not tool access》(arXiv:2607.02436)：复杂 agentic coding 中
  High→xHigh 把首次全对率从 28% 提到 89%（成本 +9~29%）——首次正确率对 effort 敏感，
  所以实现/设计/评审类不直接降到 low。

当前配置（opencode agent frontmatter `model + variant`）：

| variant | 角色 | 理由 |
|---|---|---|
| high | orchestrator / architect / backend / frontend / reviewer / ui / quant | 设计、实现、评审、研究；首次正确率优先 |
| low | test / ops / product | 执行、巡检、文档转写；失败分析复杂时由主控升级 |

观察指标（每任务记录）：成本、reasoning/output tokens、轮次、返工轮数、
reviewer 严重问题数、test FAIL/E2E 通过率。

回滚阈值：同一任务 2 轮未收敛，或某角色返工率/严重问题明显高于 max 基线 →
该角色回 high；high 组仍不收敛 → 回 max。low 组出现漏验/误判立即回 high。

配置位置：`~/.config/opencode/agents/*.md` + `.opencode/agents/quant.md`（本地工具层，
不入库）；实验结束后同步回滚或固化。

## 9. 跨会话考古（低频，省 token）

需要从历史会话补上下文时：

1. 只读根会话（`parent_id` 为空）；子 agent 会话是执行细节，不读。
2. 每个根会话只提取四类：用户消息原文、最后 3–5 条 assistant 总结、最新 `todowrite`、
   关键词命中；不读工具输出/推理过程。
3. 关键词：`待办/未完成/剩余/阻塞/soak/下一步/验收/正式时段/云端/测试残留` 等。
4. 输出映射：新决策 → `product.md`；新坑 → 角色预警表；未完成 → `docs/backlog.md`；
   体验摩擦（用户表达"别扭/不好用/不符合预期"）→ `docs/backlog.md`「UX 摩擦日志」（U-xx）；
   流程方法 → 本节。已在文档中的不重复补充。
5. **安全**：会话里可能出现明文账号/密码/AuthCode；禁止写入任何文档或提交。
   发现明文凭证只记录“需轮换”，不记录值。

## 10. 提交信息规范（2026-11-07）

适用所有代码/文档提交。目标：标题可扫描，正文能追溯为什么、改了什么、怎么验证。

- **标题**：Conventional Commits `type(scope): 简述`；不超过 50 字，不以全大写开头，结尾不加句号；scope 用 AGENTS.md #4 白名单。
- **粒度**：一个批次 = 一个提交（代码 + 测试 + 该批必需的设计/关闭账本/状态文档）；禁止把同一批拆成“实现/状态/账本”多个碎提交。独立测试基建或独立流程文档才允许单独提交。获得本地 commit 授权的批次在绿灯/checkpoint 即本地提交，不把多批/20+ 文件堆到最后；未获授权的批次按派发由主控统一提交；过程 fixup 按“提交前收口”squash。
- **提交前收口**：同一批的 fixup、状态更新、账本更新必须在提交前 squash；`git log` 只保留能独立回滚的逻辑批次，不保留过程性微提交。
- **禁止**：一个 F 拆多个提交、只改状态不改逻辑的“更新状态”提交、同一批文档反复追加提交（除非用户明确要求保留过程）。
- **正文**（空行后，顺序固定；涉及行为/数据/交易/迁移/跨模块/多文件必须写）：
  - `Why:` 问题/目标/影响面，1–2 条。
  - `What:` 改动分点，每项一行 `- ...`。
  - `Verification:` 命令/结果/证据路径；未跑写明原因。
  - `Refs:` F/R/B/G 编号或文档路径。
- 纯文案/格式/单行小修可只写标题；禁止 `修复问题`/`更新代码`/`杂项`/`wip` 这类无信息标题。
- 正文不重复标题、不复述背景、不写无关计划。
- 提交前检查 `git diff --cached`、`git diff --check`、敏感信息；只 stage 本批文件。
- 复审、回滚、兼容说明写正文；不新建提交规范文档。
