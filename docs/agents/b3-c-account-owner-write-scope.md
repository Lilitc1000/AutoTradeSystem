# B3-C 设计页：admin 查看他人 owner 时账号写操作 fail-closed

> 状态：设计待主 agent/用户确认（未实现、未 commit）
> 范围：交易账号管理写操作（update / delete / test / activate / environment correction）
> 基线事实：以当前代码为准（`router/accounts.py`、`application/account_service.py`、
> `stores/ownerScope.ts`、`views/AccountsView.vue`）。P2-01 已实现“查看他人只读”的
> 前端 UX 与交易写拦截，但账号管理写对 admin 仍由 `_ensure_access(is_admin=True)` 全放行。

## 1. 背景与目标

一句话：给 admin 的账号管理写操作建立服务端可判定的 owner scope，默认拒绝跨 owner 写，
仅保留显式、可审计的全局管理员通道。

现状风险（代码事实）：

- `_ensure_access(row, owner_id, is_admin)` 在 `is_admin=True` 时直接返回，update/delete/
  activate/test 对任意 owner 账号放行；`correct_environment` 同样只判 role。
- 前端 `AccountsView` 在他人 owner 视图隐藏/禁用全部写按钮并有函数 guard，但这是 UX 兜底；
  直连 API、脚本、前端回归 bug 均可绕过。
- update/delete/test 当前无成功审计；activate 有 `account.switch`，环境纠正有
  `account.environment_changed`。拒绝路径无统一审计。

目标不等同于“收回 admin 能力”：admin 仍可运维任意账号，但必须显式声明全局 scope 并留痕。

## 2. 不变量（设计必须始终成立）

| ID | 不变量（可检验） |
|---|---|
| INV-B3C-01 | 每个写操作先解析目标账号及 `owner_id`；解析失败即 404，禁止回落到“当前用户 active 账号”或“本人账号”。 |
| INV-B3C-02 | 默认请求（无 scope 参数）只允许写 `owner_id == 当前用户 id` 的账号；admin 无 scope 写他人账号一律 403，且业务表/Redis 无副作用。 |
| INV-B3C-03 | 任何 owner 视图 scope（显式 `owner_id`）下，账号写操作一律 403 `OWNER_SCOPE_READ_ONLY`；`test` 因有 worker/DB 副作用，同样归写。 |
| INV-B3C-04 | 跨 owner 写只有 `scope=global` 且 `role=admin` 才放行；普通用户传 `owner_id` 或 `scope=global` 一律 403。 |
| INV-B3C-05 | `owner_id` 与 `scope=global` 互斥；同传 422，不猜测优先级。 |
| INV-B3C-06 | 全局跨 owner 写必须写成功审计，且审计与业务写同一事务提交；审计失败则整体回滚并返回 5xx，禁止“业务成功、审计丢失”。 |
| INV-B3C-07 | 拒绝审计尽力写、失败只告警，不得把 403 变成 5xx（避免用审计通道探测/放大拒绝）。 |
| INV-B3C-08 | 普通用户行为不变：只能写本人账号，越权统一 404（不泄露账号归属）。 |
| INV-B3C-09 | `environment` 不可变规则不变：普通 PUT 不得改环境（同值回显除外）；纠正仅 admin，且账号无任何绑定实例；global scope 不绕过。 |
| INV-B3C-10 | `activate` 的 owner 判定以目标账号 owner 为准；预检、容量、取消 PENDING、广播均按目标 owner 执行，不因 actor 是 admin 而切到 actor 自己的 owner。 |
| INV-B3C-11 | 并发转移/删除：权限检查后必须在锁内二次复核 owner 与 scope；复核失败回滚，禁止检查后转移绕过。 |
| INV-B3C-12 | 只读接口不受影响：`GET /api/accounts`、`/switch-preflight`、对账/结算等继续允许 admin 用 `owner_id` 查看他人。 |
| INV-B3C-13 | 审计 detail 永不记录密码、auth_code、完整 payload；只记录 `password_changed`/`auth_code_changed` 布尔与字段名列表。 |
| INV-B3C-14 | 前端按钮隐藏/guard 只是 UX；后端独立校验，任何前端绕过都命中 403。 |
| INV-B3C-15 | 本设计不新增 DB 表/列/索引，不需要 migration。 |

## 3. owner scope 来源（结论）

**推荐：query 参数，与现有读接口口径一致。不用 header，不用 session。**

写接口新增两个可选 query：

- `owner_id=<uid>`：视图 scope。存在且 `!= actor.id` → 写一律 403（只读视图）；存在且
  `== actor.id` → 等价 self。
- `scope=global`：显式全局管理员模式，仅 admin。与 `owner_id` 互斥。
- 都不传：self；目标账号 `owner_id != actor.id` → 403 `CROSS_OWNER_SCOPE_REQUIRED`。

| 来源 | 结论 | 理由 |
|---|---|---|
| query | **采用** | 与现有 `GET /api/accounts?owner_id=` 及交易列表 `owner_id/aggregate` 同源；curl/日志/审计可见；FastAPI 参数校验直接；E2E 易断言 |
| header（如 `X-Owner-Scope`） | 不采用为唯一来源 | 项目现有 scope 全在 query；自定义头易被代理/日志/脚本遗漏；header 仍由客户端控制，不构成信任边界 |
| session | 不采用 | 服务端需保持无状态；admin 多标签/多客户端并发会互相污染；CLI/脚本无 session scope；重启丢失；无法表达“本次操作显式全局” |

补充：读接口 `owner_id` 语义保持“查看”；写接口 `owner_id` 语义是“当前处于只读视图”，
用 403 明确拒绝，不静默忽略。前端不得在全局请求拦截器自动注入 `owner_id`，否则 admin
查看他人时连自己账号的写操作也会被误拒。

## 4. 接口拒绝矩阵

| 接口 | 默认（无 scope） | `owner_id=他人` | `scope=global` | 说明 |
|---|---|---|---|---|
| `GET /api/accounts` | 本人 | admin 允许（读） | n/a | 不变 |
| `GET /api/accounts/{id}/switch-preflight` | 本人 | admin 允许（读） | admin 允许 | 只读，不收紧 |
| `POST /api/accounts` | 落 actor 本人 | 拒绝 `owner_id`（写） | n/a | 不提供 admin 替他人建号；保持现有能力 |
| `PUT /api/accounts/{id}` | 本人 200；他人 403 | 403 `OWNER_SCOPE_READ_ONLY` | admin 200 + 审计 | 核心收紧 |
| `DELETE /api/accounts/{id}` | 本人 200；他人 403 | 403 同上 | admin 200 + 审计 | 删除前锁内复核 |
| `POST /api/accounts/{id}/test` | 本人 200；他人 403 | 403 同上 | admin 200 + 审计 | 有 worker/DB 副作用，归写 |
| `POST /api/accounts/{id}/activate` | 本人 200；他人 403 | 403 同上 | admin 200 + 审计 | 复用 `account.switch`，补 scope 字段 |
| `PATCH /api/accounts/{id}/environment` | 普通用户 403；admin 本人 200 | 403 同上 | admin 200 + 审计 | 保留“无绑定实例”409 |
| 未来新增账号写接口 | 默认拒绝跨 owner | 403 | 需显式登记 | 白名单式，禁止默认放行 |

错误码建议（detail 用结构化 dict，保留可读 message）：

- `OWNER_SCOPE_READ_ONLY`（403）：owner 视图下发起写。
- `CROSS_OWNER_SCOPE_REQUIRED`（403）：admin 无 scope 写他人账号。
- `GLOBAL_SCOPE_ADMIN_ONLY`（403）：普通用户请求 global。
- `SCOPE_CONFLICT`（422）：`owner_id` 与 `scope=global` 同传，或 scope 非法。
- `AUDIT_UNAVAILABLE`（503）：成功写审计失败、事务已回滚。

## 5. 审计

统一原则：成功写与业务同事务；拒绝审计尽力写。

| 操作 | action | detail（必含） |
|---|---|---|
| update | `account.updated`（新增） | account_id、owner_id、actor、actor_role、scope、cross_owner、changed_fields、password_changed、auth_code_changed |
| delete | `account.deleted`（新增） | account_id、owner_id、actor、scope、cross_owner、deleted_name、instances_cleared、active_instances_stopped |
| test | `account.tested`（新增） | account_id、owner_id、actor、scope、cross_owner、ok、msg 摘要（截断，不含凭证） |
| activate | `account.switch`（复用） | 现有 old/new/draining；补 actor、actor_role、scope、cross_owner、target_owner_id |
| environment correction | `account.environment_changed`（复用） | 现有 old/new/effective/broker/warning/instance_count/reason；补 actor、actor_role、scope、cross_owner |
| 拒绝 | `account.write_denied`（新增） | actor、actor_role、account_id、target_owner_id、scope、reason code、method/path；不含凭证 |

当前代码事实：update/delete/test 无审计，本设计必须补齐；`system-account-ops.md` 中
“账号删除写审计”的描述与代码不一致，以代码为准并在本批修正。

## 6. 失败路径（逐步 fail-closed）

| 场景 | 行为 |
|---|---|
| 账号不存在 / 并发删除 | 404；不产生业务写；拒绝审计可选 |
| scope 非法 / 参数冲突 | 422 `SCOPE_CONFLICT`；无任何副作用 |
| 普通用户传 `owner_id` 或 global | 403 `GLOBAL_SCOPE_ADMIN_ONLY`；无副作用 |
| owner 视图发起写（含 test） | 403 `OWNER_SCOPE_READ_ONLY`；不启动 worker、不写 last_test |
| admin 无 scope 跨 owner 写 | 403 `CROSS_OWNER_SCOPE_REQUIRED`；业务未改，写拒绝审计 |
| 目标账号 `owner_id IS NULL` | self 一律拒绝（普通用户 404，admin 无 scope 403）；仅 admin `scope=global` 可写 + 审计 |
| 权限检查后 owner 被并发转移 | 锁内二次复核失败 → 404/409；事务回滚 |
| 成功审计写失败 | 回滚业务，503 `AUDIT_UNAVAILABLE`；不得返回成功 |
| 拒绝审计写失败 | 只记录应用日志/告警，仍返回原 403；不得变 5xx |
| activate 广播失败 | 保持现有语义：激活已提交，日志/审计记 `broadcast_ok=false`，前端提示手动重启；不因广播失败回滚切换 |
| test worker 失败/超时 | 返回原有 ok=false/422 语义；审计记失败摘要；不得泄露凭证 |
| update 尝试改 environment | 422（现有语义）；不写成功审计 |
| correct-environment 有绑定实例 | 409（现有语义）；不写环境变更成功审计 |
| 普通用户越权 | 统一 404（现有语义），不因本设计改为 403 |

## 7. 影响面与改动顺序

后端（先）：

1. `router/accounts.py`：新增写 scope 解析（`owner_id` / `scope`），映射错误码；只读接口不改。
2. `application/account_service.py`：把“is_admin 直接放行”改为 scope-aware 校验；
   - self：严格 owner 匹配（admin 对自己账号同样适用）；
   - owner：写一律拒绝；
   - global：仅 admin 放行；
   - update/delete/test 补 `with_for_update` + 锁内复核；test 探测后写结果前再复核；
   - update/delete/test 补成功审计；activate/environment 审计补 scope 字段。
3. 可选：新增小模块承载 `WriteScope` 枚举/解析，避免散落；不建新表。

前端（后）：

4. `api/accounts.ts`：写 API 增加可选 `scope?: "global"`，仅显式全局入口传；默认不传。
5. `views/AccountsView.vue` / `stores/ownerScope.ts`：维持“他人视图只读”；补测试断言
   写请求不带 `owner_id`、不自动注入 scope。B3-C 最小实现不新增“他人视图写入口”；
   如需 UI 全局运维，另做二次确认 + 显式 `scope=global`（见 §12 待确认）。
6. 测试：后端 pytest（主）、前端 Vitest、可选 E2E。

文档（收口）：`docs/features/accounts.md`、`system-account-ops.md`、`requirements/current.md`
（由 product 做 delta）。

## 8. 批次划分（可独立验收、可独立开会话）

### Wave B3-C-1：后端 scope 契约与拒绝路径

- 范围：`router/accounts.py`、`account_service.py` 的 scope 校验；update/delete/test 锁内复核；
  拒绝错误码；拒绝审计。
- 依赖：无。
- 必须守住：INV-B3C-01～05、08、11、12、14、15。
- 交付物：后端定向 pytest + 拒绝矩阵全绿；业务表未变的断言；ruff。
- 硬约束流程：实现前 1 页设计 → 只改本批 → 受影响测试 + R1 + R0 一次 → reviewer 只审本批 diff → 最多 2 轮修复。

### Wave B3-C-2：成功审计 + 前端 scope + 回归

- 范围：update/delete/test 成功审计；activate/environment 审计补字段；前端 API 可选
  `scope=global` 与只读断言；文档同步。
- 依赖：B3-C-1。
- 必须守住：INV-B3C-06、07、09、10、13；全部不变量回归。
- 交付物：审计 SQL 证据；前端 `vue-tsc` + Vitest；可选 E2E；R0 门禁一次。
- 硬约束流程同上。

## 9. 验收标准（供 test 消费）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B3C-01 | admin 无 scope `PUT /api/accounts/{他人id}` | 403 `CROSS_OWNER_SCOPE_REQUIRED`；DB 行未变 | pytest 输出 + SQL before/after |
| W-B3C-02 | admin 无 scope `DELETE /api/accounts/{他人id}` | 403；账号仍存在，保护单/实例未变 | pytest + SQL |
| W-B3C-03 | admin 无 scope `POST /{他人id}/test` | 403；`last_test_*` 未变；无 worker 启动 | pytest + SQL |
| W-B3C-04 | admin 无 scope `POST /{他人id}/activate` | 403；双方 `is_active` 未变 | pytest + SQL |
| W-B3C-05 | admin 无 scope `PATCH /{他人id}/environment` | 403；environment 未变 | pytest + SQL |
| W-B3C-06 | admin `?owner_id={他人}` 调上述 5 个写接口 | 全部 403 `OWNER_SCOPE_READ_ONLY`；无副作用 | pytest 参数化 |
| W-B3C-07 | admin `?owner_id={自己}` 写自己账号 | 200（self 正常） | pytest |
| W-B3C-08 | admin `?scope=global` 写他人账号（5 个接口） | 成功；`audit_log` 有对应 action，detail 含 `scope=global`、`cross_owner=true`、actor、target owner | pytest + SQL `SELECT action,actor,detail FROM audit_log ...` |
| W-B3C-09 | 普通用户写本人账号 | 与现状一致（200）；写他人 404 | pytest |
| W-B3C-10 | 普通用户传 `owner_id` / `scope=global` | 403；无副作用 | pytest |
| W-B3C-11 | `owner_id` 与 `scope=global` 同传 / 非法 scope | 422 `SCOPE_CONFLICT` | pytest |
| W-B3C-12 | 目标账号 `owner_id IS NULL` | 普通用户 404；admin 无 scope 403；admin global 成功 | pytest + SQL |
| W-B3C-13 | 注入审计写失败（成功写路径） | 5xx `AUDIT_UNAVAILABLE`；业务字段/删除/test 结果全部回滚 | pytest monkeypatch + SQL |
| W-B3C-14 | 在权限检查后模拟并发转移 owner | 锁内复核拒绝；无越权写 | pytest（实现裁决注入方式） |
| W-B3C-15 | global 下 `PUT` 改 environment / correct 有绑定实例 | 422 / 409；审计无成功环境变更 | pytest |
| W-B3C-16 | 拒绝审计 detail 扫描 | 不含 password/auth_code 明文或提交值 | pytest 字符串断言 + SQL |
| W-B3C-17 | 前端他人 owner 视图 | 编辑/删除/测试/设为使用/纠正/新建均不可见或不可用；无写请求 | `npx vue-tsc -b` + `vitest run tests/accounts_owner_scope.spec.ts` |
| W-B3C-18 | 前端写 API 默认不带 scope；显式 global 才带 | 请求 URL 断言 | Vitest |
| W-B3C-19 | 无新 migration | `alembic heads` 与改动前一致；无新版本文件 | 命令输出 |
| W-B3C-20 | 回归门禁 | 受影响 pytest + R1 + R0 一次通过；ruff 通过 | 测试输出/退出码 |

## 10. 非目标

- 不改读接口权限；不禁止 admin 查看他人账号。
- 不做 admin 替他人创建账号（`POST /api/accounts` 归属仍是 actor）。
- 不引入租户/组织模型、不新增 owner 表/列/索引、不做 migration。
- 不做 session/header 级服务端 scope 状态。
- 不改变 environment 不可变、纠正条件、激活受控切换语义。
- 不改变普通用户 404 与现有错误文案口径。
- 不把 test 改为异步任务、不重试策略。
- 不做“多人审批/临时提权”流程；仅显式 global + 审计。
- 不在本批统一交易写接口（下单/平仓/保护单）的 admin 跨 owner 口径；见 §11 风险。

## 11. 风险与冲突点

1. **行为收紧**：`system-account-ops.md` 验收项 #9“admin 可操作任意账号”将变为
   “admin 显式 `scope=global` 可操作”。这是产品可见行为变化，需主 agent/用户确认并更新验收口径。
2. **脚本兼容**：现有直连 API 的运维脚本/临时命令写他人账号会 403；发布说明需给出
   `scope=global` 迁移方式。
3. **交易写口径不一致**：`manual_order.py` 对 admin 仍只校验账号存在，允许对他人账号下单；
   P2-01 只在前端拦截。B3-C 只收紧账号管理写，可能留下同源缺口。建议另立 B3-D 或确认纳入。
4. **审计 fail-closed 的可用性**：DB 抖动时成功写直接 503；这是有意选择，需 ops 知晓。
5. **测试替身**：现有 `test_accounts_router.py` 直接调用 router 函数；新增 query 参数需保持
   默认值为真正的 `None`，避免测试/脚本误触 global。

## 12. 待确认问题

1. query 参数命名用 `scope=global`，还是更明确的 `write_scope=global`？（推荐前者，与现有
   `scope` 术语一致，但需确认不与列表响应 `scope` 字段混淆。）
2. admin 是否需要在“他人 owner 视图”直接执行账号写（带二次确认 + `scope=global`）？最小
   实现先不做 UI，仅保留 API；若产品要求，另加 UI 批次。
3. `test` 归为写操作（本设计）是否符合产品预期？它向柜台发起登录，确实有副作用。
4. 拒绝审计是否覆盖普通用户越权尝试？本设计只强制跨 owner/global 相关拒绝，普通用户
   404 不写，避免噪音。
5. `owner_id IS NULL` 历史账号仅允许 admin global 写，是否接受？还是要求先补 owner？
6. 是否确认本批不统一交易写接口的 admin 跨 owner 口径（风险 3）？

## 13. 命名与生命周期

- 本页：`docs/agents/b3-c-account-owner-write-scope.md`（项目期执行文档）。
- 闭环后由 product 沉淀永久教训到 `docs/agents/backend.md` / `frontend.md` / `product.md`，
  删除本页；历史由 git 保留。
