# 需求验收矩阵索引

> 本目录是当前发布期需求验收的唯一状态入口。
> 需求状态以 `current.md` 为准；实际行为以代码/运行/测试证据为准。

- `current.md`：当前发布期需求矩阵（内容随发布期更新，路径保持稳定）
- `page-actions.md`：页面/动作枚举（证据输入，不定义需求状态）
- `test-coverage.md`：动作→测试覆盖（证据输入，不定义需求状态）
- `archive/`：发布结束后归档的矩阵快照

## 发布期规则

1. `current.md` 只保留当前发布期；旧版本复制到 `archive/<release-id>.md` 后归档。
2. 需求状态只允许：VERIFIED_DONE / PARTIAL / IMPLEMENTED_UNVERIFIED / MISSING / BLOCKED / SUPERSEDED。
3. DONE 必须有代码入口、测试、页面路径、截图/E2E 证据；E2E-MOCK 最高只能 IMPLEMENTED_UNVERIFIED。
4. 实现者不能自宣完成；test 才能标 VERIFIED_DONE；reviewer 只审代码质量。
5. 冻结后只做 delta，不因单条新问题重写全量矩阵。
6. `baseline-findings.md` 是历史账本，不参与当前需求状态。
