# Wave WQ · 存量 noqa 收口与防复发门禁设计

> 状态：设计页（待主 agent / 用户确认后派发）。只做设计，不改实现。
> 关联：`docs/agents/quality-baseline.md` §3.2/§3.6/§3.9/§6/§9、G-01 冻结基线、
> `backend/pyproject.toml`、`scripts/quality/{metrics.py,ratchet.sh,README.md}`。

## 1. 背景与目标

一句话：把“1283 行 noqa + 8 个规则族长期 external + scripts 游离在 ratchet 外”的存量债务，
收敛为“每条 noqa 可审计（规则码 + 原因）、测试侧用目录级抑制收口、规则族分批启用、
新增 noqa 被门禁阻止”的可持续状态；不追求清零，不改变业务行为。

### 1.1 已核实事实（设计输入，不再重复普查）

| 项 | 事实 |
|---|---|
| 全仓 noqa | 1283 行 / 176 文件，全部带规则码，无裸 `# noqa` |
| 范围 | backend/tests 754、backend/src 419、backend/scripts 85、scripts/quality 17、backend/migrations 1、.devcontainer 4 |
| G-01 基线 | src 434 + tests 788 = 1222；当前 419 + 754 = 1173（监控范围内下降 49） |
| 规则分布 | SLF001 644、BLE001 421、PLC0415 48、ARG001/002 90、E402 32、ANN001 4、PLR0913 6、PLW0603 3、S102 2 |
| `select` | `E,F,I,UP,B,SIM,ARG,RUF100,PGH003,PGH004` |
| `external` | `SLF,BLE,ANN,PLC,PLR,PLW,TCH,S102`（注释承诺“启用后收缩”，未执行） |
| 潜在违规（`--ignore-noqa --select`） | SLF001 全仓 1173；src 30 / tests 1137 / scripts 6。BLE001 src 296 / tests 8 / scripts 37。PLC0415 src 96 / tests 275 / scripts 39。ANN001 src 0 / tests 294 / scripts 67。PLR0913 src 183。PLW0603 src 30。S102 src 2 |
| 冗余案例 | `tests/infrastructure/test_ctp_adapters.py` 已在 per-file-ignores 忽略 SLF001，仍有 109 条行内 SLF001；`tests/processes/test_trade_gateway.py` 210 条 |
| 口径噪声 | `scripts/quality` 的 17 条全部是 README 文本与 `naming_comments.py` 的 selftest 字符串，**不是真实 noqa 指令** |
| RUF100 实测 | 全配置下仅 4 条真实冗余（`backend/scripts/data/{backfill,seed_cost_profiles}.py` 的 E402），不是 README 记的 30 条 |
| 门禁缺口 | CI 用 `ruff check backend/`；pre-commit 只跑 `src tests`；根 `scripts/quality` 与 `.devcontainer` 不在 ruff 门禁内 |
| ruff 版本 | 0.17.1（`backend/.venv`） |
| `external` 里的 TCH | 全仓 TCH/TC noqa = 0，可直接移除 |

> 数字以批内实测为准（口径差异 ≤5% 时按实测修正，不硬编码）。`metrics.json` 当前记录 419/754。

### 1.2 设计立场

1. **启用规则 ≠ 改代码**：规则启用前先把全部触发点变成“有效抑制（带原因 noqa）”或“安全收窄”，
   启用后 ruff 全绿、行为零变化。
2. **测试私有访问不逐行抑制**：tests 用目录级 `per-file-ignores` 收口，删除 600+ 行行内 noqa。
3. **src 的宽泛 `except` 默认保留**：fail-closed/消费循环/对账/回调边界的 `except Exception`
   是设计需要，只补原因，不为了数字删除或强行收窄。
4. **外部清单只减不增**：每启用一个规则族，同步从 `external` 移除对应前缀，否则 RUF100 无法
   识别该族的冗余 noqa。
5. **门禁双轨**：存量只减不增；新增 noqa 必须带规则码 + 原因；策略配置（select/external/
   per-file-ignores）变更必须显式登记。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| NQINV-01 | 启用任一规则码前，该码在门禁范围内的**所有真实触发点**都已被“带原因 noqa”或“安全收窄”覆盖；启用后 `ruff check` 退出 0 | WQ-07、WQ-08、WQ-09 |
| NQINV-02 | `external` 只减不增；启用规则时同步移除对应前缀，禁止用 external 掩盖已启用规则的冗余 | `noqa_policy.py check`（WQ-04） |
| NQINV-03 | 新增/被改行的 noqa 必须是 `# noqa: <CODE[, CODE]> - <原因>`，原因不得为空、不得只是规则码/批次号/占位符 | `noqa_policy.py check --staged`（WQ-03） |
| NQINV-04 | 无原因 noqa 存量只减不增（按目录冻结）；裸 `# noqa` 恒为 0（PGH004） | WQ-02、WQ-03 |
| NQINV-05 | 禁止为降低计数删除 fail-closed 宽泛 `except`；BLE001 的删除/收窄必须给出等价行为证明与测试 | reviewer + WQ-11、WQ-15 |
| NQINV-06 | tests 私有成员/局部 import/缺注解只允许目录级 per-file-ignores 收口；**src 禁止**用 per-file-ignores 忽略 SLF/BLE/PLC/S102 | `noqa_policy.py check`（WQ-05） |
| NQINV-07 | 禁止全局关闭规则、禁止把 `--ignore-noqa` / `--no-respect-gitignore` 类绕过写进门禁脚本 | 脚本 code review + WQ-05 |
| NQINV-08 | 每批只改本批范围；纯注释批的 diff 不含非 noqa 代码行；改代码批必须有行为等价说明 | WQ-10、WQ-11 |
| NQINV-09 | 每批完成后收紧 baseline，`ratchet.sh baseline` 必须与当前树一致；可收紧未收紧 = 失败 | `bash scripts/quality/ratchet.sh baseline`（WQ-12） |
| NQINV-10 | 统计范围覆盖 backend/src、backend/tests、backend/scripts、backend/migrations、.devcontainer、scripts/quality；不得有游离 Python 目录 | `noqa_policy.py report`（WQ-06） |
| NQINV-11 | 门禁 fail-closed：工具缺失、基线缺失/损坏、git 不可用、解析失败一律非 0，禁止静默跳过 | 注入测试（WQ-02～WQ-05） |
| NQINV-12 | `select` 只增不减：已启用规则不得被移出或重新加入 external | `noqa_policy.py check`（WQ-04、WQ-14） |
| NQINV-13 | 行为不变：非注释批必须跑受影响测试 + R0/R1；交易/风控/对账路径必须 T2 | WQ-15 |
| NQINV-14 | 本设计不改 API/DB 契约，不新增业务规则；noqa 之外的代码变更仅限“类型注解、局部 import 上移、等价异常收窄” | reviewer + WQ-11 |

## 3. 存量分类矩阵

| 类别 | 规模（实测） | 处置 | 目标 |
|---|---|---|---|
| tests SLF001 | 行内 641；潜在 1137 | `tests/**` per-file-ignores `["SLF001"]`，删除行内 noqa | 行内 0 |
| tests ANN / PLC0415 | 行内少量；潜在 294 / 275 | `tests/**` per-file-ignores `["ANN001","ANN002","ANN202","PLC0415"]` | 行内 0 |
| tests ARG / E402 / F401 | 剩余有效抑制 | 保持行内 noqa，补原因；ARG 已启用，属真实抑制 | 保留 |
| src SLF001 | 行内 3；潜在 30（19+6+2+2+1） | 逐条：改为公共 API 或加带原因 noqa | ≤3 |
| src BLE001 | 行内 362；潜在 296（application 92 / infra 28 / router 16 / composition 2 / processes 158） | 默认保留 + 补原因；仅明确安全处收窄；删冗余 noqa | ≈296（带原因） |
| src PLC0415 | 行内 48；潜在 96 | 默认保留（延迟导入）+ 补原因；能安全上移的上移 | ≈96（带原因） |
| src ANN / PLW0603 / S102 | ANN 0 潜在；PLW 30；S102 2 | ANN 直接启用；PLW/S102 默认保留 + 补原因 | 带原因 |
| backend/scripts | 行内 85；BLE 37、PLC 39、SLF 6、ANN 67 | 目录级 per-file-ignores（ANN/PLC）+ BLE 补原因；SLF 逐条 | 行内下降，可审计 |
| scripts/quality | 17 条均为文本/字符串 | 不纳入 grep 口径；用 tokenize 精确口径确认真实为 0 | 0，且被门禁覆盖 |
| migrations / .devcontainer | 1 / 4（E402/F401） | 保留有效抑制 + 补原因；纳入 ruff 门禁 | 可审计 |
| 已启用规则的冗余 noqa | 4（E402） | 直接删除 | 0 |

处置原则：
- **删除**：仅限“规则未启用/已被 per-file-ignores 覆盖”导致的冗余 noqa，以及同一行重复码。
- **保留 + 补原因**：真实触发点，尤其是 fail-closed/消费循环/对账/外部回调/延迟导入。
- **显式抑制**：tests 用 per-file-ignores；src 只允许行内 noqa + 原因，不允许目录级忽略业务规则。
- **安全收窄**：仅当异常类型可从调用链证明，且有测试覆盖；否则不碰。

## 4. 规则启用与外置收缩顺序

| 顺序 | 规则码 | 启用前提 | `external` 变化 | 说明 |
|---|---|---|---|---|
| 1 | SLF001 | tests per-file-ignore + src 30 / scripts 6 处理完 | `SLF` 移除 | 收益最大（641 行删除） |
| 2 | ANN001/002/202 | tests/scripts per-file-ignore + src 残留处理 | `ANN` 移除 | src 潜在 0，低风险 |
| 3 | BLE001 | src 296 / scripts 37 全部带原因或安全收窄 | `BLE` 移除 | 数量不降，但可审计 |
| 4 | S102 | src 2 条逐条确认（策略 CODE 执行） | `S102` 移除 | 量小 |
| 5 | PLW0603 | src 30 条逐条（全局状态） | `PLW` 移除 | 中风险 |
| 6 | PLC0415（可选/延后） | src 96 条处理；tests/scripts per-file-ignore | `PLC` 移除 | 循环依赖风险，最后做 |
| — | PLR0913 | **本轮不启用** | 保留 `PLR` | src 183 点，重构价值低/噪声大；登记移除条件 |
| — | TCH | 已无 noqa | 直接移除 | external 收敛 |
| 最终 | — | — | 仅 `PLR`（或空） | 每步只减不增 |

启用机制（必须原子执行，同一 commit）：
1. `external` 移除前缀；
2. `select` 加入该前缀下所有现存码（用 `git grep -oE 'noqa:[^#]*'` 核实没有漏码）；
3. 该前缀的触发点已全部覆盖；
4. 运行 `ruff check`，RUF100 必须 0（external 移除后冗余 noqa 会暴露）；
5. 更新 `noqa_policy` baseline。

> 注意：`external` 是前缀级；移除 `ANN` 后若 select 只加 `ANN001`，`ANN002/ANN202` 的 noqa 会被
> RUF100 判 non-enabled。因此按“前缀 + 该前缀下所有现存码”整组启用。

## 5. 批次矩阵

> 每批硬约束（沿用项目惯例）：实现前 1 页本批设计 → 只改本批范围 → 受影响测试 + R1 + R0
> 一次 → reviewer 只审本批 diff → 最多 2 轮修复 → 证据落盘 → baseline 收紧。
> T0=单文件/脚本自测；T1=受影响子集；T2=全量（pytest/vue-tsc）；T3=真实环境（本设计不涉及）。
> 每批可独立开会话执行；批次表即跨会话交接物。

| 批次 | 范围 | 依赖 | 风险 | T | 主要交付 | 验收 | 停止条件 |
|---|---|---|---|---|---|---|---|
| **WQ-A** 门禁与口径 | `noqa_policy.py`、`baseline/noqa_policy.json`、`metrics.py` 扩范围、CI/pre-commit 对齐、文档 | 无 | 低 | T0/T1 | 检查脚本（report→block）、策略基线、scripts 覆盖 | WQ-01～06、WQ-13 | 脚本误报 >20% → 降 report 并记录，不绕过 |
| **WQ-B1** SLF001 收口 | tests per-file-ignores、删 641 行内、src 30、scripts 6 | A | 中低 | T1 | 启用 SLF001、external 移除 SLF | WQ-07～10、WQ-14 | src 新违规 >36（120%）→ 回滚启用 |
| **WQ-B2** ANN 收口 | tests/scripts per-file-ignores、删行内 ANN、src 残留 | B1 | 低 | T1 | 启用 ANN、external 移除 ANN | WQ-07～10 | 出现 src 未预判触发点 → 停 |
| **WQ-C1** BLE·application | `src/.../application` 92 点补原因/安全收窄 | B2 | 中低 | T2 | 只改注释（默认） | WQ-11、WQ-15 | 需要改契约/状态机 → 停，回 architect |
| **WQ-C2** BLE·infra/router/composition | 46 点 | C1 | 中低 | T2 | 同上 | 同上 | 同上 |
| **WQ-C3** BLE·processes | 158 点（含 trade_gateway） | C2 | 中 | T2 | 同上 | 同上 | 同上 |
| **WQ-C4** BLE·scripts | backend/scripts 37 点 + 根 scripts/quality 复核 | C3 | 低 | T1 | 同上 | 同上 | 同上 |
| **WQ-D** 启用 BLE001 | 全仓确认 + select/external | C1-C4 | 中高 | T2 | 启用 BLE001 | WQ-07、WQ-08、WQ-14 | 新违规 >0 或 RUF100 大量未预期 → 回滚 |
| **WQ-E1** PLC·application | src application 触发点补原因/上移 | D | 中 | T2 | 延迟导入原因化 | WQ-15 | 引入循环依赖/import-linter 红 → 回滚该文件 |
| **WQ-E2** PLC·其他 src/scripts | 其余 src + scripts | E1 | 中 | T2 | 同上 | 同上 | 同上 |
| **WQ-E3** 启用 PLC0415 | tests/scripts per-file-ignore + select/external | E2 | 中高 | T2 | 启用 PLC0415 | WQ-07、WQ-14 | 循环依赖或误报 → 保持 external，登记移除条件 |
| **WQ-F** 小规则与收口 | S102 2、PLW0603 30、TCH 移除、PLR 决策、最终 baseline/文档 | D | 中低 | T1/T2 | 启用 S102/PLW；external 收敛 | WQ-07～14 | PLW 需改全局结构 → 保留 + 原因 |

批次依赖链：`A → B1 → B2 → C1 → C2 → C3 → C4 → D → E1 → E2 → E3 → F`。
C 各子批可按域并行准备，但启用 BLE（D）必须等 C 全部完成；E 可选，若成本超阈值可整批延后。

## 6. 每批详述

### 6.1 WQ-A：门禁与口径（零业务改动）

前置：无。目标：先把“以后怎么拦”建好，再动存量。

操作：
1. 新增 `scripts/quality/noqa_policy.py`（设计契约见 §7），先以 `--report-only` 接入。
2. 新增 `scripts/quality/baseline/noqa_policy.json`，冻结：`external_max`、`select_required`、
   `per_file_ignores`、`unreasoned`（按目录）、`by_code`（按目录 × 规则码）。
3. `metrics.py` 扩范围：新增 `backend_scripts_noqa`、`backend_migrations_noqa`；
   `.devcontainer` 与 `scripts/quality` 由 `noqa_policy.py` 精确覆盖（避免 grep 字符串误计）。
4. CI `ruff check backend/` 改为 `ruff check --config backend/pyproject.toml backend/ scripts/quality .devcontainer`；
   pre-commit 的 ruff 范围从 `src tests` 扩到 `src tests scripts migrations`，并加
   `python3 scripts/quality/noqa_policy.py check --staged`。
5. 删除 4 条已启用规则的冗余 noqa（E402）；同步 `external` 移除 `TCH`（无 noqa）。
6. baseline 首次冻结（含新指标），`ratchet.sh baseline --update --reason`。

交付物：脚本 + baseline + CI/pre-commit diff + 文档（README/quality-baseline）。
验收：WQ-01～06、WQ-13。
回滚：脚本与配置整体回退；不影响业务代码。
停止：脚本对存量误报 >20% → 先修规则（连续两次同类误报升级为规则修正），不删除检查。

### 6.2 WQ-B1：SLF001（删除 641 行 + 启用）

前置：A。操作（原子）：
1. `per-file-ignores` 加 `"tests/**" = ["SLF001"]`（保留已有按文件条目）。
2. `select` 加 `SLF001`，`external` 移除 `SLF`。
3. 删除 tests 中 641 条行内 `# noqa: SLF001`：用 `ruff check --select RUF100 --fix` 后
   **逐文件 review diff**，确认只删 noqa、不动代码；`test_ctp_adapters.py` 的 109 条与
   `test_trade_gateway.py` 的 210 条是重点核对项。
4. src 30 点：19（`strategy_live_code_context.py`）+6+2+2+1 逐条判断；能改公共 API 的改，
   否则 `# noqa: SLF001 - <原因>`。
5. scripts 6 点：逐条或按文件 per-file-ignores（需登记并写移除条件）。
6. 更新 baseline（tests noqa 大幅下降）。

验收：WQ-07～10、WQ-14。回滚：恢复 `select/external/per-file-ignores` 与注释（git revert）。
停止：src 新违规 >36，或删除 diff 出现非 noqa 行变更 → 停。

### 6.3 WQ-B2：ANN 族（低风险）

前置：B1。操作：`tests/**`、`backend/scripts/**` per-file-ignores `["ANN001","ANN002","ANN202"]`；
`select` 加三个码，`external` 移除 `ANN`；删除行内 ANN noqa；src 若出现残留逐条补注解或加原因。

验收：WQ-07～10。回滚：配置回退。停止：src 出现未预判触发点且无法安全补注解 → 停。

### 6.4 WQ-C1～C4：BLE001 存量合规化（不启用）

前置：B2。操作：按域逐条处理 296 + 37 个触发点，**默认只加/改注释**：
- 保留宽泛 `except` 的，写 `# noqa: BLE001 - <为什么必须宽泛：消费循环不退出/对账失败告警后继续/外部回调边界/清理路径>`；
- 可安全收窄的（调用链只可能抛某类异常），改为具体异常并补测试；
- 删除冗余 BLE noqa（启用后 RUF100 会暴露，本批先清）。
每子批一个 commit，只改一个域。processes/trade_gateway 的 158 点单列 C3，reviewer 重点审。

验收：WQ-11、WQ-15；每子批 `ruff check` 仍绿（规则未启用，不应新增报错）。
回滚：按子批 revert 注释；不涉及行为。
停止：任何收窄需要改状态机/契约/重试语义 → 停，回 architect；不得为数字删除 except。

### 6.5 WQ-D：启用 BLE001

前置：C1-C4 全部完成。操作：`select` 加 `BLE001`，`external` 移除 `BLE`；跑 RUF100 清残留冗余；
更新 baseline。验收：WQ-07、WQ-08、WQ-14。回滚：恢复 select/external（保留 C 批注释）。
停止：启用后新违规 >0，或 RUF100 出现大量未预期 unused（说明 C 批漏覆盖）→ 回滚并补 C。

### 6.6 WQ-E1～E3：PLC0415（可选/延后）

前置：D。操作：src 96 点默认保留延迟导入 + 原因（循环依赖/启动开销/可选依赖）；
能安全上移的上移；tests/scripts 用 per-file-ignores；最后启用 PLC0415。
验收：WQ-15、WQ-07、WQ-14；import-linter 契约不新增违规。
回滚：按文件回退 import 位置。
停止：出现新循环依赖、import-linter 红、或单文件需改契约 → 保持 external，登记移除条件。

### 6.7 WQ-F：小规则与最终收口

前置：D（E 可选）。操作：
- S102（2 条）：确认策略 CODE 执行边界，保留 + 原因或替换为受限执行器；启用 `S102`。
- PLW0603（30 条）：默认保留 + 原因（全局状态是设计）；能安全收敛的收敛；启用 `PLW0603`。
- `external` 移除 `TCH`；`PLR0913` 保持 external，写入移除条件（“后续拆解长参数编排签名”）。
- 最终收紧全部 baseline，更新 `quality-baseline.md` 落地状态、`scripts/quality/README.md`、
  `backend.md`/`test.md`/`reviewer.md` 的命令与审查项。

验收：WQ-07～14。回滚：配置回退。停止：PLW 收敛需改全局结构 → 保留 + 原因，不强行改。

## 7. 防复发门禁设计

### 7.1 新增脚本 `scripts/quality/noqa_policy.py`（设计契约，不写实现）

子命令：
```text
noqa_policy.py check [--scope all|backend|scripts|quality] [--staged] [--base REF] [--report-only]
noqa_policy.py report [--json]
noqa_policy.py baseline [--update --reason <原因>]
```

检查项（全部 fail-closed）：
1. **语法**：复核 PGH004（裸 `# noqa` = 0）；禁止 file-level `# ruff: noqa`。
2. **原因**：新增/被改行必须匹配 `# noqa: <CODE[, CODE]> - <原因>`；原因去空白后 ≥8 字符，
   且不得仅为规则码、批次号、`TODO`、`暂缓` 等占位；存量无原因按目录冻结（只减不增）。
3. **策略**：
   - 实际 `external ⊆ baseline.external_max`（只减不增）；
   - 实际 `select ⊇ baseline.select_required`（已启用不得回退）；
   - `per-file-ignores` 与 baseline 快照一致；任何变更必须 `baseline --update --reason`，
     且新增条目必须带注释说明“测试/协议语义 + 移除条件”。
4. **范围**：`backend/src`、`backend/tests`、`backend/scripts`、`backend/migrations`、
   `.devcontainer`、`scripts/quality`。
5. **口径**：用 Python `tokenize` 提取 `COMMENT` token 中的 noqa，避免把 README/字符串里的
   `# noqa` 误计（这是 scripts/quality 17 条为假阳性的根因）。
6. **git**：`--staged` 用索引快照；`--base` 用 merge-base diff；无 git / 基线缺失 / 解析失败
   一律非 0（禁止按空基线放行）。

`report --json` 输出：`{scope: {total, unreasoned, by_code, files}}`，供 test 取证与 reviewer 对照。

### 7.2 baseline `scripts/quality/baseline/noqa_policy.json`

```json
{
  "version": 1,
  "external_max": ["SLF", "BLE", "ANN", "PLC", "PLR", "PLW", "S102"],
  "select_required": ["E", "F", "I", "UP", "B", "SIM", "ARG", "RUF100", "PGH003", "PGH004"],
  "per_file_ignores": { "tests/**": ["SLF001"], "...": [] },
  "unreasoned": { "backend/src": 0, "backend/tests": 0, "backend/scripts": 0 },
  "by_code": { "backend/src": { "BLE001": 0 }, "backend/scripts": { "BLE001": 0 } }
}
```

语义：
- `external_max`：允许的最大 external 集合；每次启用后更新为更小集合，**永不放宽**。
- `select_required`：必须保持启用的集合；新增启用追加，**永不移除**。
- `per_file_ignores`：显式登记快照；变更需 `--update --reason`（受控新增，不是只减）。
- `unreasoned` / `by_code`：只减不增，用于证明 SLF/BLE 真在下降。

### 7.3 门禁接入点

| 位置 | 检查 | 失败行为 |
|---|---|---|
| pre-commit | `ruff check`（staged 范围，含 scripts/migrations）+ `noqa_policy.py check --staged` | 非 0 阻止提交；工具缺失按 §6 fail-closed |
| CI lint | `ruff check --config backend/pyproject.toml backend/ scripts/quality .devcontainer` + `noqa_policy.py check --scope all` | 非 0 红 |
| CI test | 现有 pytest；行为相关批追加 R0/R1 | 非 0 红 |
| ratchet | `ratchet.sh backend` 已含 metrics；A 批把新指标与策略校验接入 | 非 0 红 |
| reviewer | 新增 noqa / per-file-ignores / external 变更 / 删 except 必须给原因与移除条件 | 无依据拒绝 |

### 7.4 如何阻止四类复发

| 复发形态 | 拦截点 |
|---|---|
| 新增无原因/裸 noqa | PGH004 + `noqa_policy.py check --staged`（NQINV-03/04） |
| 新增 per-file-ignores 掩盖问题 | 策略基线快照 + 变更需 `--update` + reviewer（NQINV-06） |
| 把规则码加回 `external` 或从 `select` 移除 | `external_max` / `select_required` 校验（NQINV-02/12） |
| 新目录游离（如 scripts/migrations） | 范围清单 + `report` 未映射目录非 0（NQINV-10） |

## 8. 目标数字（不要求清零）

| 节点 | noqa 上限（粗口径） | 说明 |
|---|---|---|
| 起点 | 1283 | 以实测为准 |
| WQ-A 后 | 1279 | 删 4 条冗余 E402；新增 scripts/migrations 指标 |
| WQ-B1 后 | ≤640 | 删 tests SLF 641 + src SLF 3 + scripts 6 收口 |
| WQ-B2 后 | ≤635 | 删 tests ANN 行内 |
| WQ-C 后 | ≤590 | 删冗余 BLE noqa，补原因不增数 |
| WQ-D 后 | ≤590 | 启用 BLE，数量不增 |
| WQ-E 后 | ≤560 | 删 tests PLC 行内，src 保留延迟导入原因 |
| WQ-F 后 | ≤555 | S102/PLW 收口 |
| **最终** | **≤600** | 以 src 保留的 BLE/PLC 带原因 noqa 为主体；不追求清零 |

硬约束：任一节点不得高于上一节点；`backend_tests_noqa` 目标 ≤130，`backend_src_noqa` 目标 ≤420
（降幅主要在 tests 与冗余）。具体值以批内实测后 `baseline --update` 冻结为准。

## 9. 失败路径与停止条件

| 场景 | 行为 |
|---|---|
| 启用规则后触发点超出预估 120% | 回滚该批启用（select/external），保留已完成注释/收窄；先补覆盖再重试 |
| per-file-ignores 未按预期生效（glob/路径） | 自测：tests 新写私有访问 ruff 应 0，src 新写应非 0；不生效则停，修配置 |
| RUF100 暴露大量未预期 unused | 说明 per-file-ignores 覆盖了一批行内 noqa；逐文件核实不是删了活跃抑制再继续 |
| 收窄 except 需要改状态机/契约/重试 | 停，回 architect；禁止“为数字”改行为 |
| import 上移引入循环依赖 / import-linter 红 | 回滚该文件，保留延迟导入 + 原因；E 批可整批延后 |
| 测试红 | 停，回滚本批代码变更；纯注释批不得因测试红继续 |
| 工具/基线/git 不可用 | fail-closed 非 0；禁止打印“跳过”后放行 |
| 并行批次 baseline 冲突 | 后合并者 rebase 重算；禁止手工“取一个” |
| 误报 >20% | 修规则并记录；连续两次同类误报升级为规则修正；不得删除规则或排除整个目录 |

## 10. 验收标准（供 test 消费）

> 所有命令输出落 `/tmp/` 或 `backend/data/acceptance/`；回报只写退出码与关键行。
> `RUFF=backend/.venv/bin/ruff`；容器内等价命令由 test 按 `docs/agents/test.md` 选择。

| 编号 | 验收项 | 命令 / 操作 | 通过判定 |
|---|---|---|---|
| WQ-01 | 门禁脚本可运行且幂等 | `python3 scripts/quality/noqa_policy.py check --scope all`；`... baseline` | 退出 0；连续两次结果一致 |
| WQ-02 | 裸 noqa 被拒 | 临时文件加 `x = 1  # noqa`，`git add` 后跑 `noqa_policy.py check --staged` | 非 0，指出文件行；删除后恢复 0 |
| WQ-03 | 无原因/占位原因被拒 | 临时加 `# noqa: BLE001`、`# noqa: BLE001 - TODO` | 非 0；改为具体原因后 0 |
| WQ-04 | external 反弹被拒 | 临时把 `SLF` 加回 `external` | `noqa_policy.py check` 非 0 |
| WQ-05 | 未登记 per-file-ignores 被拒 | 临时加 `"src/**" = ["BLE001"]` | 非 0；撤销后 0 |
| WQ-06 | 报告覆盖全范围 | `noqa_policy.py report --json` | 含 backend/src、tests、scripts、migrations、.devcontainer、scripts/quality；字段 total/unreasoned/by_code/files |
| WQ-07 | ruff 全绿 | `cd backend && .venv/bin/ruff check src tests scripts migrations --no-cache`；根目录 `ruff check --config backend/pyproject.toml backend/ scripts/quality .devcontainer` | 退出 0 |
| WQ-08 | RUF100 = 0 | 全配置 `ruff check` 输出无 `RUF100` | 0 命中 |
| WQ-09 | 测试侧抑制生效 | tests 新写 `obj._priv` → ruff 0；src 新写 → ruff 非 0 | 符合预期 |
| WQ-10 | 纯注释批 diff 干净 | `git diff -U0 -- <本批文件> \| grep -vE '^[+-].*# noqa'` | 除 noqa 行外无非注释增删 |
| WQ-11 | BLE 收窄等价 | 每个收窄点：`git diff` + 对应测试名 + 异常来源说明 | reviewer 确认行为等价；无测试覆盖的收窄不接受 |
| WQ-12 | baseline 已收紧 | `bash scripts/quality/ratchet.sh baseline` | 退出 0，无“待更新” |
| WQ-13 | scripts 覆盖 | CI 命令包含 `scripts/quality`；pre-commit 含 `scripts migrations` | 配置 diff 可见；负向注入能被拦 |
| WQ-14 | 规则不回退 | 从 `select` 删除已启用码或加回 `external` | `noqa_policy.py check` 非 0 |
| WQ-15 | 行为回归 | 按 `docs/agents/test.md` 跑受影响子集 + R1 + R0 一次（非注释批追加 T2） | 全绿；证据路径记录 |
| WQ-16 | 文档同步 | `quality-baseline.md` 落地状态、`scripts/quality/README.md`、`backend.md`/`test.md`/`reviewer.md` | 命令/指标/审查项与实现一致 |

## 11. 非目标

- 不追求 noqa / `type: ignore` 清零；只要求可审计、不增长、有计划下降。
- 不通过删除宽泛 `except`、收窄 fail-closed、关闭规则、全仓删 noqa 来“变绿”。
- 不启用 PLR0913（本轮），不重构长参数签名。
- 不改变 API、DB schema、交易状态机、账号隔离、时区口径。
- 不重写测试逻辑；tests 只做目录级抑制与删冗余 noqa。
- 不引入新 lint 工具；复用 ruff + 现有 ratchet 脚本。
- 不把 `scripts/quality` 的文档/字符串算作 noqa；以 tokenize 口径为准。

## 12. 待确认问题（交主 agent / 用户裁决）

1. **tests 目录级抑制范围**：`tests/**` 忽略 `SLF001`、`ANN*`、`PLC0415` 是否接受？
   代价是测试中私有访问/局部 import/缺注解不再有 lint 提示，收益是删除 600+ 行 noqa。
2. **src BLE001 以“保留 + 补原因”为主**（不强制收窄 296 点）是否接受？noqa 数量不会明显下降，
   但每条可审计；强制收窄会触碰 fail-closed 行为。
3. **PLC0415 是否本轮启用**？96 个 src 触发点，循环依赖风险中高；可整批延后并保持 external。
4. **PLR0913 是否维持 external 不启用**？src 183 点，重构价值低。
5. **scripts/quality 纳入 ruff 门禁**需要改 CI/pre-commit 范围，是否批准？
6. **metrics 扩范围**：新增 `backend_scripts_noqa`、`backend_migrations_noqa`；
   `.devcontainer`/`scripts/quality` 只用 `noqa_policy` 精确口径，是否接受？
7. **noqa 原因格式**：`# noqa: <CODE> - <原因>`，原因 ≥8 字符，是否合适？是否也覆盖 `# type: ignore`？
8. **目标数字**：最终 ≤600（不清零）、tests ≤130、src ≤420，是否接受？
9. **每批 per-file-ignores 新增**是否必须 reviewer 显式批准并在 baseline 写移除条件？
10. **WQ-E（PLC）是否列为可选批**，若成本超阈值允许只登记不移除？

## 13. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 删除 tests 行内 noqa 时误删有效抑制 | ruff 红/掩盖问题 | 只删 RUF100 判定 unused 的行；逐文件 review；WQ-09 负向自测 |
| external 移除后 RUF100 暴露大量冗余 | 批次膨胀 | 先 A 批用 `--ignore-noqa` 盘点；按前缀整组启用；E 批可延后 |
| BLE 补原因流于形式 | 门禁失效 | 原因必须写“为什么必须宽泛”；reviewer 抽检；`unreasoned` 只减不增 |
| 规则启用后 CI 与本地 ruff 版本不一致 | 本机绿/CI 红 | 版本 pin（0.17.1）；镜像与 CI 对齐；QG-14 复用 |
| per-file-ignores 成为新垃圾桶 | 掩盖 src 问题 | NQINV-06 禁止 src 目录级忽略；变更需登记 + 移除条件 |
| 批次并行冲突 baseline | 门禁误红 | 依赖链串行；后合并者 rebase 重算 |
| 统计口径变化导致历史数字不可比 | 误判升降 | 旧指标保留；新口径用 `noqa_policy.report`；A 批一次性说明并冻结 |

## 14. 后续批次登记（2026-12-12）

| 批次 | 范围 | 触发原因 | 处理原则 |
|---|---|---|---|
| WQ-DUP | 测试重复块 | WQ-B1 删除 noqa 注释后 jscpd 暴露既有测试重复（backend clones 196→201，+8/-3，全在 tests） | 不直接删除测试；完全重复的合并/参数化，共享 setup 抽 helper；优先恢复到 196 或更低 |
| WQ-SLF | src SLF001 28 条 | WQ-B1 优先行为零风险，未全部公共 API 化 | 逐文件判断：能公开的公开，测试依赖内部状态的保留带原因 noqa；不得加 src 目录级忽略 |
| WQ-FE | 前端抑制门禁 | WQ-A 只覆盖 Python noqa；前端也需要防 AI 无原因绕过 | 已落地：`suppression_policy.py` + ESLint `reportUnusedDisableDirectives`；当前真实抑制 0 |
| WQ-FMT | ruff format 历史债 | `ruff format --check backend/` 当前 477 文件待格式化、173 已格式化 | 独立批次；先 `ruff format` 后跑 ruff/mypy/ratchet/T1；不得与行为改动混批 |
| WQ-LINT | 前端既有 lint 债 | 当前 `npm run lint` 有 6 errors / 41 warnings，门禁改动未新增 | 独立收敛；先规则分类，不为了变绿关闭规则 |

> WQ-DUP/WQ-SLF/WQ-FMT/WQ-LINT 不阻塞 WQ-B2/C/D；按用户节奏执行。WQ-FE 已完成配置与自测。

## 15. 生命周期

- 本设计页在 WQ 批次派发前需主 agent / 用户确认；确认后按 §5 矩阵逐批执行。
- 每批完成后：收紧 baseline → 更新 `docs/agents/quality-baseline.md` 的落地状态小节 →
  reviewer 只审本批 diff。
- WQ-F 收口后：由 product 把“noqa 治理永久规则”沉淀到 `backend.md`/`reviewer.md`/
  `quality-baseline.md`，删除本设计页，git 历史保留。
- 命名：批次 `WQ-A`～`WQ-F`，验收 `WQ-01`～`WQ-16`；不与现有 Wave 编号复用。
