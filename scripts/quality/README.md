# scripts/quality/：质量 Ratchet 入口（G-01）

设计基线见 `docs/agents/quality-baseline.md`。本目录只做**检查与基线维护**，
不改业务代码；所有检查在工具/基线缺失时 **fail-closed**（非 0，不静默跳过）。

## 门禁分层（fail-closed）

| 层 | 执行内容 | 缺失/失败行为 |
|---|---|---|
| `pre-commit`（`.husky/pre-commit`） | staged 命中文件：ruff check + `ruff format --check`（版本须匹配 `backend/pyproject.toml` 固定的 `ruff==0.17.8`）、mypy `--warn-unused-ignores`、vue-tsc、Prettier、noqa/typeignore/前端抑制语法/naming/docs（按路径触发） | 任何工具/脚本缺失或检查失败一律非 0，输出修复提示；UNC/跨文件系统直接非 0 |
| `pre-push`（`.husky/pre-push`） | 本地完整：后端先跑 CI 等价 Ruff（版本校验 + `ruff check backend/` + `ruff check scripts/quality .devcontainer --config backend/pyproject.toml` + `ruff format --check backend/`），再跑全量 pytest（`-o addopts='' -q`；强制 `DATABASE_URL` 为 `*_test` 测试库、校验 `REDIS_URL`、拦截 `warnings summary`）+ `mypy --warn-unused-ignores src` + `ratchet.sh backend`；前端 `ratchet.sh frontend` + `npm run quality` + `npx vue-tsc -b` + `npm test` + `npm run build` | 容器优先/本机兜底；容器内自动安全加载 `.devcontainer/.env`（仅 `/.dockerenv`），缺 `*_test` 库/Redis/工具/依赖一律非 0 并说明修复方式；UNC/跨文件系统直接非 0；网络型 `npm audit` 不上本地 |
| CI（`.github/workflows/ci.yml`） | 权威全量：workflow/服务统一 `TZ=Asia/Shanghai`；backend ruff + `ratchet.sh backend` + `mypy --warn-unused-ignores src` + pytest（backend job 注入 postgres/redis services 与 `*_test` DATABASE_URL/ATS_TEST_DATABASE_URL/REDIS_URL，pytest 前用 asyncpg `ALTER DATABASE ... SET timezone='Asia/Shanghai'` 并新会话断言，连库/Redis 用例真实执行；捕获日志拦截 `warnings summary`）；frontend `ratchet.sh frontend` + `npm run quality` + `npx vue-tsc -b` + `npm test` + `npm run build` + frontend `npm audit` + root lockfile `npm audit --package-lock-only`（审计目标 0） | 对应 job 红（含时区断言失败/warnings summary）；backend job 以 setup-node + `frontend` 下 `npm ci` 提供 jscpd，不跳过重复检查 |

- E2E（Docker Compose 隔离栈、容器构建与真实账号/行情）保持批次门禁/T3 手动 lane，
  **不在基础 CI**；`scripts/test/run_e2e.sh` 业务行为不变。
- `commit-msg` 门禁保持不变。

## 命令

```bash
# 后端：体量 + 指标 + 测试 helper 重复 + jscpd 重复块 + 模块边界 + import-linter 分层契约 + vulture 死代码
bash scripts/quality/ratchet.sh backend

# 只检查暂存区（pre-commit 用）
bash scripts/quality/ratchet.sh backend --staged

# 前端：体量 + 指标 + 测试 helper 重复 + jscpd 重复块（ESLint/knip/madge/Prettier 见 frontend `npm run quality`，CI 必跑）
bash scripts/quality/ratchet.sh frontend

# 前端重复代码（jscpd；G-01-D 前端部分，需在 frontend 目录执行）
(cd frontend && npm run duplication)
# 等价于：npx jscpd src tests --config .jscpd.json

# 文档治理门禁（结构/索引/引用/历史残留；随 backend/frontend/all 自动执行；husky pre-commit 仅在 staged 含 docs/ 或 AGENTS.md 时自动执行）
python3 scripts/quality/docs_check.py check
bash scripts/quality/ratchet.sh docs

# 全量：backend + frontend
bash scripts/quality/ratchet.sh all

# check 是 all 的别名（CI 入口）；可配 --base 指定比较基线
bash scripts/quality/ratchet.sh check --base origin/dev

# 校验基线是否与当前树一致（只读）
bash scripts/quality/ratchet.sh baseline

# 生成/收紧基线：存量只减不增，必须带原因
bash scripts/quality/ratchet.sh baseline --update --reason "G-01-B 初始基线"

# 命名与注释批次号（G-09-A）：check / baseline / explain
python3 scripts/quality/naming_comments.py check --scope all
python3 scripts/quality/naming_comments.py baseline --update --reason "<原因>"
python3 scripts/quality/naming_comments.py explain --scope backend
python3 scripts/quality/naming_comments.py explain identifier_batch --scope frontend
bash scripts/quality/ratchet.sh explain naming

# 解释单个指标/文件/重复 helper/重复统计
bash scripts/quality/ratchet.sh explain backend_src_noqa
bash scripts/quality/ratchet.sh explain backend/src/futures_trading/processes/trade_gateway.py
bash scripts/quality/ratchet.sh explain helper:FakeRedis --scope backend
bash scripts/quality/ratchet.sh explain dup:backend

# 模块边界 ratchet（G-08-A）：检查 / 解释 / 生成或收紧 baseline
python3 scripts/quality/module_boundaries.py check --config backend/.module-boundaries.toml
python3 scripts/quality/module_boundaries.py check --json            # CI/证据
python3 scripts/quality/module_boundaries.py explain --summary
python3 scripts/quality/module_boundaries.py explain --domain account
python3 scripts/quality/module_boundaries.py explain account_runtime
python3 scripts/quality/module_boundaries.py baseline                # 校验/首次生成（幂等）
python3 scripts/quality/module_boundaries.py baseline --update --reason "<只减不增的原因>"

## 域注册一致性（G-14）

```bash
python3 scripts/quality/domain_registry.py check
```

校验 `.module-boundaries.toml` 的 `[domains.*]/target_layers/public`、`.importlinter`
的 `full-layers`、实际 `application/<domain>/__init__.py` 或 `common/__init__.py`、
public 路径四者一致。新增域未同时更新、缺包、缺 public、缺 layer、存在未登记域目录均失败；
已接入 `ratchet.sh backend`。
```

## 体量阈值（已确认）

| 类别 | 新增文件 warn | 新增文件 fail | 被改净增 | 存量冻结 |
|---|---|---|---|---|
| Python 业务 `backend/src/**` | 600 | 800 | +100 | >=3000 净增 <=0 |
| Python 测试 `backend/tests/**` | — | 800 | +100 | >=3000 净增 <=0 |
| Vue `frontend/src/**/*.vue` | 500 | 800 | +80 | >=3000 净增 <=0 |
| TS `frontend/src/**/*.ts` | 500 | 800 | +80 | >=3000 净增 <=0 |

- 迁移、`*.d.ts`、生成文件不适用；禁止把业务代码挪到 `tests/` 规避体量规则。
- 被改文件若当前 <3000，改动后不得 >=3000；存量 >=3000 文件进入
  `baseline/file_size.json.frozen`，只能缩小/拆出，不能增长。
- `baseline/file_size.json.warn` 是存量预警清单（后端 >=1500、前端 >=1200），
  只做可观测，不参与失败判定。

## 指标（baseline/metrics.json）

| 指标 | 说明 |
|---|---|
| `backend_src_noqa` / `backend_tests_noqa` | 含 `noqa` 的行数（grep 口径，含注释/字符串） |
| `backend_scripts_noqa` / `backend_migrations_noqa` | `backend/scripts`、`backend/migrations` 含 `noqa` 的行数 |
| `backend_src_type_ignore` / `backend_tests_type_ignore` | 含 `type: ignore` 的行数 |
| `frontend_bare_fetch` | 裸 `fetch(` 行数（排除 `api/client.ts`） |
| `frontend_dup_req` | 重复定义 `async function req` 的文件数 |

所有指标**只减不增**。下降后用 `baseline --update --reason <原因>` 收紧；
上升直接失败。例外：本批 `external` 缩减（规则启用）时，`*_noqa` 指标允许重新基线化，
baseline 记录 `ruff_external`；未缩减 external 时仍严格只减不增。
`ruff_external` 是配置快照：`check` 要求与当前 pyproject 一致；`baseline --update`
以 HEAD 已提交配置判定“新启用前缀”，并拒绝 baseline 含 HEAD 之外的条目（手工写回
已移除前缀即失败）。自测见 `scripts/quality/tests/test_metrics.py`。

> 口径差异：`metrics.py` 用 `git grep noqa` 统计“含 noqa 子串的行”，会把说明文字/
> 字符串也算进去；`noqa_policy.py` 用 Python `tokenize` 只统计真实 `COMMENT` 指令。
> 两者**并存但不可直接比较**（例如 `scripts/quality` 的说明文字只计入 grep 口径，
> WQ-A 已用 tokenize 证明其真实 noqa 为 0）。策略门禁以 `noqa_policy.py` 为准。

## noqa 策略门禁（WQ-A）

脚本 `noqa_policy.py`，基线 `baseline/noqa_policy.json`；覆盖 `backend/src`、
`backend/tests`、`backend/scripts`、`backend/migrations`、`.devcontainer`、
`scripts/quality`。设计见 `docs/agents/quality-baseline.md` §3.16；历史 WQ 设计页已按生命周期删除（见 git 历史）。

- **口径**：Python `tokenize` 提取真实 `COMMENT` 中的 `# noqa`，README/字符串里的
  `noqa` 不计（`scripts/quality` 真实 noqa = 0）。
- **硬规则**：裸 `# noqa`、文件级 `# ruff: noqa` / `# flake8: noqa` 恒为 0
  （ruff 把后两者都当作整文件放行，不能只依赖 PGH004）；新增/被改行必须是
  `# noqa: <CODE[, CODE]> - <原因>`，原因去空白 ≥8 字符，且不得只是 TODO/暂缓/批次号/规则码。
- **存量**：无有效原因 noqa 按目录冻结，只减不增（`unreasoned`）；`by_code` 按
  scope × code 同样只减不增——新增带原因的抑制也会让对应 code 上升并被 `check` 拦截。
   例外：本批从 HEAD `external` 移入 `select` 的规则码（如 WQ-B1 的 `SLF001`）其抑制允许
   重新基线化（启用前无显式抑制）；其它码仍只减不增。`external_max` 必须与当前
   pyproject external 一致且不高于 HEAD 已提交配置，手工写回已移除前缀会被拒绝。
- **策略**：`external` 只减不增、`select` 只增不减、`per-file-ignores` 必须与基线快照一致；
  `baseline --update` 拒绝为 `src/**` 新增 per-file-ignore（NQINV-06），已有 src 条目也不得新增忽略码
  （现有 ctp adapters/worker 的 ARG002 协议例外保留）。baseline 固定六范围全量，不提供 `--scope`。
- **降级开关**：`--report-only` 只用于本地接入观察，输出 `[noqa-policy][degraded]`；
  与 `--staged`/`--base` 同用或在 CI/pre-commit 环境使用会直接失败，ratchet 硬门禁不传该参数。
- **fail-closed**：无 git、基线缺失/损坏、源码解析失败一律非 0，不按空基线放行。

```bash
python3 scripts/quality/noqa_policy.py check --scope all          # CI / 全量
python3 scripts/quality/noqa_policy.py check --staged             # pre-commit
python3 scripts/quality/noqa_policy.py check --base origin/dev    # 变更行 + merge-base
python3 scripts/quality/noqa_policy.py report --json              # 六范围统计（total/unreasoned/by_code/files）
python3 scripts/quality/noqa_policy.py baseline                   # 校验基线一致（幂等，全量）
python3 scripts/quality/noqa_policy.py baseline --update --reason "<只减不增的原因>"
python3 scripts/quality/tests/test_noqa_policy.py                 # 门禁负向自测（标准库）
bash scripts/quality/ratchet.sh backend --base origin/dev         # 已接入 check（--scope all + --base）
```

当前冻结（WQ-B1，tokenize 口径）：src 444 / tests 113 / scripts 85 / migrations 1 /
.devcontainer 4 / scripts/quality 1；其中无有效原因 src 75、tests 76、scripts 50。
实际触发点数据以 `report` 输出为准，不在文档硬编码。

## type ignore 策略门禁（WQ-TYPE-A/B）

脚本 `typeignore_policy.py`，基线 `baseline/typeignore_policy.json`；覆盖与 noqa 相同的
六个 scope（`backend/src`、`backend/tests`、`backend/scripts`、`backend/migrations`、
`.devcontainer`、`scripts/quality`）。设计见 `docs/agents/quality-baseline.md §3.26/§3.27`。

- **口径**：Python `tokenize` 只统计真实 `COMMENT` 中的 `# type: ignore`；字符串/docstring
  里的同名文本不计。
- **硬规则**：禁止无 code 的 `# type: ignore`；新增/被改行必须是
  `# type: ignore[<code>[, <code>]]  # <原因>`（原因去空白 ≥8 字符，拒绝 TODO/暂缓/规则码/批次号）。
  **mypy 2.4 不接受 `] - <原因>`**（会报 `Invalid "type: ignore" comment` 并让抑制失效），
  因此原因用第二个 `#` 引入；旧 ` - ` 形式仅解析兼容。
  存量 `total`/`unreasoned` 按 scope 冻结，只减不增；新增带原因也会因 total 上升被拦截。
- **变更行**：`--staged` 读 git 索引；`--base REF` 比较 merge-base 后的 diff。
- **fail-closed**：无 git、基线缺失/损坏、解析失败、基线含 no-code 存量一律非 0。

```bash
python3 scripts/quality/typeignore_policy.py check --scope all   # CI / 全量
python3 scripts/quality/typeignore_policy.py check --staged      # pre-commit
python3 scripts/quality/typeignore_policy.py report --json       # 六范围统计
python3 scripts/quality/typeignore_policy.py baseline            # 校验基线一致（幂等）
python3 scripts/quality/typeignore_policy.py baseline --update --reason "<只减不增的原因>"
python3 scripts/quality/tests/test_typeignore_policy.py          # 门禁负向自测（标准库）
bash scripts/quality/ratchet.sh backend --base HEAD              # 已接入 check（--scope all + --base）
```

当前冻结（WQ-TYPE-B 补原因后）：src 80 / tests 195 / scripts 3 / migrations 0 /
.devcontainer 0 / scripts/quality 2（合计 280）；六范围 `unreasoned` 均为 **0**，
原因逐条具体（见 `docs/agents/quality-baseline.md §3.27`）。

## 前端抑制语法门禁（WQ-FE）

脚本 `suppression_policy.py`，扫描 `frontend/src`、`frontend/tests` 的
`.ts/.tsx/.js/.vue`。ESLint 的 `@typescript-eslint/ban-ts-comment` 仍在 ESLint 层；
本脚本是独立的标准库门禁，不依赖 npm/ESLint 配置。

- **行级**：`eslint-disable-next-line` / `eslint-disable-line` / `@ts-ignore` /
  `@ts-expect-error` 必须写成 `-- <原因>`；原因去空白后 ≥8 字符，且不能只是
  TODO/暂缓/规则码/开发批次号。
- **文件级**：`eslint-disable`（非 next-line/line）与 `@ts-nocheck` 一律禁止。
- 只认注释中的指令（`//`、`/* */`、Vue `<!-- -->`）；字符串、模板字符串、正则字面量
  与普通注释中的同名文本不计。当前存量 **0**；不提供 baseline，发现存量先报告，
  不得放宽规则或写入基线绕过。
- `--staged` 读 git 索引（pre-commit）；`--report-only` 只用于本地观察，禁止与
  `--staged` 同用或在 CI/pre-commit 环境使用。

```bash
python3 scripts/quality/suppression_policy.py check
python3 scripts/quality/suppression_policy.py check --staged
python3 scripts/quality/suppression_policy.py report --json
python3 scripts/quality/tests/test_suppression_policy.py
```

已接入 `bash scripts/quality/ratchet.sh frontend` 与 `.husky/pre-commit`
（`frontend/(src|tests)` 的 ts/tsx/js/vue staged 文件存在时）。

## 用户可见文案门禁（ui_copy）

脚本 `ui_copy.py`；口径真相源 `docs/agents/product.md`「用户可见文案规范」，执行清单
`docs/backlog.md §2A`。只扫描用户可见文本，不做代码/字段名的全局 grep：

- `.vue`：`<template>` 文本节点 + 静态属性 `title/placeholder/aria-label/description/label`；
  忽略 moustache（`{{ ... }}`）、指令/动态属性、标签/属性名、注释；`<script>` 块按 TS 中文串规则扫描。
- `.ts`：含至少一个中文字符的字符串字面量；忽略注释、正则、纯英文技术串与 `${...}` 表达式。
- 排除 `frontend/tests`、`frontend/src/**/*.spec.ts`、`node_modules` 与生成文件
  （`*.gen.*`、`*.generated.*`、`*.d.ts`）。
- P0 禁用词覆盖 product 清单（bwrap / sandbox / 沙箱、Redis / PostgreSQL、canonical / final、
  outbox、fail-closed、idempotent、ownership、DRAINING、PRECHECK、next_open、R-10、
  M4-F-\d+、STRATEGY_PLAN、kind=CODE / LEGACY、roll_adjust=none、reduce-only、retained、
  ARMED、`bar` 裸词、`[A-Z]-\d+` 需求编号）；裸 `PLAN/IR/CODE` 只在用户可见文本中报告
  （「执行计划（PLAN）」等首次写法允许）。
- 退出码：0 无命中；1 有命中；2 未知 scope/路径/读取错误（fail-closed）。

```bash
python3 scripts/quality/ui_copy.py check --scope frontend
python3 scripts/quality/tests/test_ui_copy.py
bash scripts/quality/ratchet.sh frontend   # 已接入 run_ui_copy
```

## 重复代码（jscpd，G-01-D 前端部分）

配置：`frontend/.jscpd.json`；`minTokens=100`、`minLines=10`；扫描 `frontend/src` 与
`frontend/tests`；只排除 `dist/node_modules/*.d.ts/generated（*.gen.*、*.generated.*）/
fixtures/screenshots/snapshots/test-results`，**不排除整个 `tests/`**。

```bash
cd frontend && npm run duplication
```

当前基线（2026-12-06，commit `753c9fb`）：**84 个重复块**，重复行 2,024 / 110,907（1.82%），
重复 token 12,623 / 728,400（1.73%）。其中 TypeScript 80 块（2.63%）、CSS 4 块（1.86%）、
Vue/template 0 块。后续不得高于该基线；当前重复率 1.82%，远低于误报调整阈值 20%；
若配置调整导致误报/重复率超过 20%，须记录原因并重新冻结基线。

## 测试 helper 基线（frontend）

`baseline/test_helpers.json` 记录前端 `frontend/tests/**/*.ts` 中已知重复 helper 的当前定义
文件数。核心函数 helper：`jsonResponse` 30、`fetchStub` 11、`mountView` 14、`localTs` 6、
`mountChart` 5，以及 `login` 11、`shot` 14、`installBarsMock` 6 等 E2E helper。当前
`scripts/quality/test_helpers.py` 的扫描口径同时包含顶层 `const`，因此基线共 **140 个重复名 /
506 处定义**；完整清单以 `baseline/test_helpers.json` 的 `scopes.frontend` 为准。复核命令：

```bash
cd frontend && grep -rnE '(function|const) (jsonResponse|fetchStub|mountView|localTs|mountChart)\b' tests --include='*.ts'
python3 scripts/quality/test_helpers.py check --scope frontend
```

同一 helper 的定义数只减不增，新增同名重复定义为 0。若后续把扫描口径收窄为纯函数 helper，
需按新口径重算基线（只减不增）。基线已存在时收紧：

```bash
python3 scripts/quality/test_helpers.py baseline --update --scope frontend --reason "<原因>"
```

## 测试 helper 基线（backend，G-01-D 后端部分）

`scripts/quality/test_helpers.py` 扫描 `backend/tests/**/*.py` 的顶层 `def` / `class`
（跳过 `test_*` 与 `class Test*`），把同名定义出现 >1 次视为重复；基线
`baseline/test_helpers.json.scopes.backend` 冻结存量次数。**新增重复或次数上升 = 失败**，
存量只减不增；`--staged` 用 git 索引快照扫描（pre-commit）。当前基线：**185 个重复名 /
822 处定义**（`FakeRedis` 7、`FakeBus` 7、`Demo` 28、`_alembic` 25 等）。

```bash
python3 scripts/quality/test_helpers.py check --scope backend
python3 scripts/quality/test_helpers.py check --scope backend --staged
python3 scripts/quality/test_helpers.py explain FakeRedis --scope backend
python3 scripts/quality/test_helpers.py baseline --update --scope backend --reason "<原因>"
```

规则边界：已在 baseline 登记的名称次数只能下降；当前新出现的同名重复（未登记）直接失败，
不允许靠 `baseline --update` 写入，必须先收敛到 `backend/tests/support/` 或复用现有 helper。

## 重复代码（jscpd，G-01-D 后端部分）

配置：仓库根 `.jscpd.json`（后端使用；前端使用自己的 `frontend/.jscpd.json`）；
`minTokens=100`、`minLines=10`；后端扫描整个 `backend/`，排除 `migrations/`、`generated/`、
二进制与 `.venv`/`__pycache__`，**不排除 `tests/`**。包装脚本 `duplication.py` 把 jscpd
报告写入临时目录，基线 `baseline/duplication.json` 冻结每个范围的重复块数、重复行数与百分比；
`clones`/`duplicated_lines` 上升即失败；`percentage` 仅报告，只有绝对重复量也上升时才作为
失败证据（分母效应见 `docs/agents/quality-baseline.md` §3.23）；`lines`/`sources` 只记录不判定
（总行数随新代码增长属正常）。

```bash
python3 scripts/quality/duplication.py check --scope backend
python3 scripts/quality/duplication.py check --scope all
python3 scripts/quality/duplication.py explain --scope backend
python3 scripts/quality/duplication.py baseline --update --reason "<原因>"
```

当前基线（2026-12-06）：后端 **202 块 / 4,661 重复行 / 1.92%**（243,185 行、443 源文件）；
前端复用 `frontend/.jscpd.json`，**84 块 / 2,024 行 / 1.82%**（110,907 行、420 源文件）。
重复检测全局生效，`ratchet.sh backend --staged` 时仍全量扫描（更严格，不静默跳过）。

## 模块边界（G-08-A）

配置：`backend/.module-boundaries.toml`；检查器 `scripts/quality/module_boundaries.py`；
baseline `scripts/quality/baseline/module_boundaries.json`。设计见
`docs/agents/_g08-module-boundary-design.md §3.2/§5.2`。

A 阶段只做**文件级 ratchet**，不搬业务文件、不建域子包、不改 `.importlinter` 例外。
设计 §3.5/§3.6 的 infrastructure/router/processes 映射是后续提取批的搬迁清单；A 阶段
checker 只扫 application，不在配置中重复声明（避免未参与检查的死配置）：

- 扫描 `trading/application/**/*.py`（不含 `__init__.py`）之间的 import，按显式文件清单映射到
  `kernel/account/market_data/risk_protection/settlement/roll/execution/strategy` 8 个逻辑域；
- 目标层序（左高右低）：`strategy > roll > settlement > execution > risk_protection >
  market_data > account > kernel`；低层 import 高层 = **向上边**；
- 允许：同域、目标为 `kernel`（共享契约）、目标在 `[public]` 白名单；
- 其余跨域业务边必须在 baseline 中；新增跨域、新增向上、baseline stale、未映射文件、
  新增模块环均**非 0**；`[public]` 只解除跨域检查，不解除向上边规则；
- `baseline --update` 只允许边数/域方向/环数减少或同域对路径重写，必须带 `--reason`；
- 配置/baseline 缺失或损坏、源码 AST 解析失败、未解析 application import 一律 fail-closed；
- `ratchet.sh baseline`（backend/all）会同时校验模块边界 baseline；`--update` 仍受
  “只减不增/同域对路径重写”约束。

当前实际盘点（2026-12-08，按 checker 输出，不硬编码）：

| 项 | 数量 |
|---|---:|
| application 模块（不含 `__init__`） | 125 |
| 业务域跨域边（baseline 冻结） | 71 |
| 其中向上边 | 13 |
| application→kernel 允许边（不冻结） | 40 |
| 存量模块级环 | 3 |

> 设计文档盘点为 70/13/39/3；实现按 AST 实际输出为 71/13/40/3（差 1 条
> `strategy_live_code_protective -> protective_order_service` 与 1 条
> `signal_pipeline -> ports` 口径差异，均 ≤5%）。以 checker 输出为准，未调整映射对齐错数。

负向验证（5 类均非 0，还原后 0）：

```bash
# 新增跨域（向下）：strategy_dto -> quota_service
# 新增向上：main_contract_service -> strategy_service
# baseline stale：向 baseline 写入不存在的边
# 未映射：application/__g08_unmapped_probe.py
# 新增环：account_write_scope <-> account_environment
```

## 依赖方向（backend/.importlinter）

- `domain` 不得依赖 `application` / `infrastructure` / `router` / `processes`；
- `application` 不得依赖 `router` / `processes`；
- `infrastructure` 不得依赖 `application`。

存量 **22 处** `infrastructure -> application` 已在 `backend/.importlinter`
的 `ignore_imports` 登记（G-01-B 登记 6 处 + G-01-C 实测补登 16 处：`application.dtos`、
`account_environment`、回测编排 `roll/signal_pipeline/strategy/builtin_semantics`、
CTP `account_service/ports/ctp_subscription_registry`），**只减不增**；G-01-C 不伪造修复。
移除条件：G-01-E 把 `Bar/Tick/account_environment` 等 DTO/契约下沉 `common/`，并拆解
回测/CTP 对 application 编排的直连后，逐行删除对应条目。

## vulture

- 配置在 `backend/pyproject.toml` 的 `[tool.vulture]`（`min_confidence = 80`）；
- 框架/协议隐式使用的符号登记在 `backend/vulture_whitelist.py`；
- 白名单**不得**用于隐藏业务死代码。

## 命名与注释（G-09-A）

脚本 `naming_comments.py`，基线 `baseline/naming_comments.json`；扫描
`backend/src`、`backend/tests`、`frontend/src`、`frontend/tests` 的 Python/TS/Vue 源码。

- **标识符**：`b7_` / `f80_` / `S02_` 等批次前缀（1–2 位数字）、`_20261209` 日期后缀。
  允许 `INV_*`、`R10_*`、`E2E_*`、`*_REVISION`（Alembic）。
- **注释/文档/测试标题**：`Wave`、`批次N`、`B8-D`、`G-01-E3` 等开发批次号；
  `TODO/FIXME/HACK/XXX`、`兼容`、开发语义的 `临时`。
- **`临时` 口径**：只把明确的开发临时债（如临时兼容层/临时补丁）计为命中；
  `临时文件/目录/库/账号/故障/休市/日历/E2E/策略/参数/改/绕行/flow/DATA_ROOT/设为/失败/方案/Parquet`
  等技术或测试短语由 `_TECHNICAL_TEMP_RE` 排除，不误报（根词清单以脚本为准）。排除规则只针对
  正常技术/测试短语，禁止用宽泛规则放行开发债。
- **`兼容` 口径**：只用于描述**真实旧路径/旧数据/旧调用**（如旧全局键只读回源、历史
  NULL 行、旧 code 字符串）；当前协议、当前输入容错与当前 payload 必须直接描述当前语义，
  不能写成「兼容」。
- **`noqa` 行**：不再整行跳过。检测前先剥离 `noqa[:规则码]` 与常见 lint 规则码
  （`F401`/`BLE001`/`SLF001` 等），只保留真实豁免原因参与批次/兼容/临时检测；
  纯规则码不会被误当批次 token。`# noqa: BLE001 - <原因>` 的原因若含开发批次/
  `兼容`/开发语义 `临时` 仍会命中。
- **永久规则 allowlist**：`INV-*`、`R10*`（风控不变量）、`Q-R*`（裁决编号）、
  裸 `P0`–`P5`（优先级/严重级别）。
- 存量按「文件 x 类别」冻结：新增文件出现命中、同文件命中数上升即失败；
  规则版本变化、未映射代码文件（`.js/.tsx/.jsx` 等）、基线缺失/损坏均 fail-closed。
- `--staged` 用 git 索引快照；`ratchet.sh backend|frontend|all` 已接入。

```bash
python3 scripts/quality/naming_comments.py check --scope all
python3 scripts/quality/naming_comments.py check --scope backend --staged
python3 scripts/quality/naming_comments.py explain --scope all
bash scripts/quality/ratchet.sh baseline --update --reason "<只减不增的原因>"

# noqa 剥离口径自测（纯规则码不命中；原因里的批次/兼容/临时仍命中）
python3 scripts/quality/naming_comments.py selftest
```

## 前端 feature 边界（G-12）

脚本 `frontend_boundaries.py`，baseline `baseline/frontend_boundaries.json`；
扫描 `frontend/src/**/*.{ts,vue}` 的静态/动态 import。

- `features/A` 跨 feature 只能经 `features/B`（`index.ts`）出口，禁止 deep import；
- feature 不得 import `views/`；`api|lib|components|stores|shared` 不得 import feature；
- `router.ts` 只能 import feature 公开出口；
- 新增 feature/顶层目录/业务 view 未登记、新增跨 feature 公开边、feature 依赖环均失败；
- `views/` 只允许应用壳（Login/Setup/Password/NotFound）；迁移/新增 feature 后更新 baseline。

```bash
python3 scripts/quality/frontend_boundaries.py check
python3 scripts/quality/frontend_boundaries.py check --json
python3 scripts/quality/frontend_boundaries.py baseline --update --reason "<原因>"
bash scripts/quality/ratchet.sh frontend   # 已接入
```

## 当前基线状态（2026-12-06，commit 5066580）

- `file_size.json`：后端 6 个 >=3000 文件冻结（`trade_gateway.py` 6699、
  `strategy_live_runtime.py` 5991、`strategy_service.py` 4182、`router/trading.py` 3213，
  以及测试 `test_trade_gateway.py` 6986、`test_strategy_live_runtime.py` 3055）；
  后端 19 个 1500–3000（含测试）、前端 11 个 >=1200 进入预警清单。
- `metrics.json`：`noqa` 存量 1222 行（src 434 + tests 788）、
  `type: ignore` 366 行（src 103 + tests 263）、裸 fetch 7、重复 req 13。
- Ruff 新增 `RUF100, PGH003, PGH004`：
  - `PGH003` / `PGH004` 当前 0 命中（存量 `type: ignore` / `noqa` 均带规则码）；
  - `RUF100` 若直接全量检查会报 1222 条，因为大量 `noqa` 是给**尚未启用**的
    规则族（BLE/SLF/ANN/PLC/PLR/PLW/TCH/S102）预留的。G-01-B 已把上述规则族
    加入 `[tool.ruff.lint].external` 作为存量冻结，剩余真实 unused-noqa
    为 **30 条**（E402 21、E501 3、UP041 2、TCH002/B018/ARG001/ARG002 各 1；
    不删存量，留 G-01-C 清理）。
- `test_helpers.json`（G-01-D）：后端 185 个重复名 / 822 处定义，前端 140 个 / 506 处；
  `FakeRedis`/`FakeBus` 各 7 处已冻结，新增重复定义被拒。
- `duplication.json`（G-01-D）：后端 202 块 / 4,661 行 / 1.92%，前端 84 块 / 2,024 行 / 1.82%；
  jscpd 配置为根 `.jscpd.json` + `frontend/.jscpd.json`，`--staged` 仍全量检测。
- `module_boundaries.json`（G-08-A）：125 个 application 模块全部映射；baseline 冻结 71 条
  业务跨域边（其中向上 13 条）与 3 个同域模块环；kernel 允许边 40 条只记录不冻结。
  `ratchet.sh backend` 已接入 `module_boundaries.py check`，失败即非 0。
- `naming_comments.json`（G-09-A）：后端 386 个文件命中 1,771 处、前端 189 个文件命中 463 处
  （批次注释 2,013、标记词 160、标识符 23、测试标题 38）；存量只减不增。
- `vulture` / `import-linter` 已加入 `backend` dev 组；本机尚未安装、镜像未重建时
  `ratchet.sh backend` 会 fail-closed。按 `AGENTS.md #2` 重建 10 服务共用镜像后，
  用 `docker exec` 或容器内命令复核。

## 非目标

- 不在本入口实现前端 ESLint/knip/madge/Prettier；前端统一由 `cd frontend && npm run quality` 执行并接入 CI，ratchet 继续负责体量/重复/命名/边界/抑制检查。
- 前端 jscpd 重复检查已按 G-01-D 前端部分落地，入口为 `frontend/package.json` 的
  `duplication`，后端/CI 统一入口 `ratchet.sh` 会一并检查（见上节）；
- 不自动修改业务代码、不自动删除 `noqa`；
- 不把基线当“通过”的默认值：基线缺失/损坏一律失败。
- G-08-A 模块边界 checker 只做文件级 ratchet：不搬业务文件、不建域子包、不改
  `.importlinter` 的 22 条 `infra → application` 例外；域子包建立后按设计 §5.3 逐步切
  import-linter `layers`/`forbidden`。
