# 需求验收矩阵索引

> 本目录是当前发布期需求验收的唯一状态入口。
> 需求状态只以 `current.md` 为准；实际行为以代码/运行/测试证据为准。

## 文档职责（canonical）

| 文档 | 唯一职责 | 禁止写入 |
|---|---|---|
| `current.md` | 当前发布期需求状态、冻结 delta、需求级缺口 | 待办流水账、历史设计页、重复的实现细节 |
| `README.md` | 本目录索引与文档边界 | 需求统计副本、冻结口径长文 |
| `page-actions.md` | 页面/动作静态枚举（证据输入） | 需求状态、DONE 判定 |
| `test-coverage.md` | 动作→测试覆盖（证据输入） | 需求状态、DONE 判定 |
| `archive/` | 发布结束后的矩阵快照 | 当前状态 |

外部 canonical：

- `docs/backlog.md`：唯一待办/阻塞/批次归属；不承担需求完成状态。
- 历史验收证据：查 git 历史 / `backend/data/acceptance`；当前不维护独立历史账本。
- `docs/features/*.md`：只描述当前行为/已知限制；不写需求 DONE。
- `docs/agents/product.md`：里程碑与阶段摘要；不替代 `current.md`。

## 发布期规则

1. 需求状态只允许：`VERIFIED_DONE` / `PARTIAL` / `IMPLEMENTED_UNVERIFIED` / `MISSING` /
   `BLOCKED` / `SUPERSEDED` / `EXEMPT`；EXEMPT 必须写决定人、原因与证据边界。
2. `current.md` 已冻结（`v2 FROZEN 2026-11-14`）：只做 delta，不重写全量矩阵；旧版本进
   `archive/<release-id>.md`，历史细节查 git。
3. DONE 必须有代码入口、测试、页面路径、截图/E2E 证据；E2E-MOCK 最高只能
   `IMPLEMENTED_UNVERIFIED`。
4. 实现者不能自宣完成；test 才能标 `VERIFIED_DONE`；reviewer 只审代码质量。
5. 文档不得互相复制统计数字：需要数字时链接 `current.md §0.3/§0.4`；需要待办时链接
   `docs/backlog.md`；需要历史证据时链接 git 历史/backend/data/acceptance。
6. 新增文档前先确认上表没有对应职责；一个事项只保留一个 canonical 位置，其余只链接不复述。
