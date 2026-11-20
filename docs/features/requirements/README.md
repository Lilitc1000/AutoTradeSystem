# 需求验收矩阵索引

> 本目录是当前发布期需求验收的唯一状态入口。
> 需求状态以 `current.md`（`v2 FROZEN 2026-11-14`）为准；实际行为以代码/运行/测试证据为准。

- `current.md`：当前发布期需求矩阵（已冻结；只做 delta，路径保持稳定）
- `page-actions.md`：页面/动作枚举（证据输入，不定义需求状态）
- `test-coverage.md`：动作→测试覆盖（证据输入，不定义需求状态）
- `archive/`：发布结束后归档的矩阵快照

## 发布期规则

1. `current.md` 只保留当前发布期；旧版本复制到 `archive/<release-id>.md` 后归档。
2. 需求状态只允许：VERIFIED_DONE / PARTIAL / IMPLEMENTED_UNVERIFIED / MISSING / BLOCKED / SUPERSEDED。
3. DONE 必须有代码入口、测试、页面路径、截图/E2E 证据；E2E-MOCK 最高只能 IMPLEMENTED_UNVERIFIED。
4. 实现者不能自宣完成；test 才能标 VERIFIED_DONE；reviewer 只审代码质量。
5. **已冻结（`v2 FROZEN 2026-11-14`）**：只做 delta，不因单条新问题重写全量矩阵；不保留旧版候选/并行口径。
6. `baseline-findings.md` 是历史账本，不参与当前需求状态；`docs/features/*.md` 只描述现状。

## 冻结口径速查（详见 `current.md §7.1`）

- 流动性：门槛三组（10 万 / 50 万 / 散户可做）；仅散户组内 Top20 高、21-40 中、其余低；默认散户组高+中；
  `UNKNOWN` 不默认；前端不显示 `NO_GATE`。
- 策略：新建双入口（常用策略只表单 / 自定义 CodeMirror6 + `PARAM_SCHEMA`）；表单显示 label 不显示 key；
  禁止 JSON；默认策略在用户创建时 seed 普通副本，删后不重建。
- 多周期：一个策略 = `STRATEGY_PLAN` + `Strategy IR`（多规则条件树/状态机）或 `CODE`；每周期独立指标/ATR；
  只用闭合 bar；同品种持仓归属开仓规则、平到 0 释放；默认不反手/不叠加/不接管外部持仓；执行 `next_open` 单根窗口、无 TTL。
  **B8-A～E 已实现；R-23.1/23.5/23.6/23.7/23.8 `VERIFIED_DONE`，R-23.2/23.3/23.4 `PARTIAL`（R-23.3 仅 LIVE 子段 BLOCKED，LIVE 启用需用户书面决定；证据缺口见 current.md §7.1.4）。2026-11-20：R-23.4 手工平到 0/外部不接管 T3 PASS，但换月 T1 发现问题（修复仅 stash）、账号隔离 BLOCKED，仍 PARTIAL；R-23.2 真实网络断线 BLOCKED。**
- 回测 R-11、结算 R-17 子项按证据逐条判定：**2026-11-15 已回写 R-11.1/2/4/6、R-17.1/17.2、P2-01 为 VERIFIED_DONE；B6 再回写 R-11.3/11.5、R-17.3；B6.5 再回写 R-11.7/11.8、R-02；B7 再回写 R-20/R-21/R-22/R-24 与 R-11.10**；
  R-11.9/11.12、R-03 仍 PARTIAL，R-17.4/5/6 仍 IU；**R-23.1/23.5/23.6/23.7/23.8 已 VD，R-23.2/23.3/23.4 PARTIAL（R-23.3 仅 LIVE 子段 BLOCKED，LIVE 需用户书面决定）；R-25 已 VD（前端 `e1108e2` + 真实浏览器 E2E 2 passed + Vitest）**（详见 `current.md §0.4`）。
- 当前统计：**VD 77 / PARTIAL 13 / IU 35 / MISSING 0 / SUPERSEDED 3 / BLOCKED 1（仅 W-MA-F），合计 129**（2026-11-18 夜盘 + R-23.5 T3 回写后）。
