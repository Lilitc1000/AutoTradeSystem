# B7 设计页：流动性三组/散户评级（R-21）、默认策略副本（R-22）、策略双入口（R-24）

> 状态：设计待主 agent/用户确认（本设计页未提交；工作区另有一版未提交 WIP 实现，差异见 §10-10）
> 范围：R-21 流动性评分与默认选择（含 R-20 门槛三组契约）、R-22 用户默认策略副本、R-24 新建策略双入口
> 基线事实：以当前代码为准（`trading/router/market.py`、`application/strategy_service.py`、
> `application/user_service.py`、`router/auth.py`、`router/strategies.py`、`frontend/src/lib/instrumentGroups.ts`、
> `views/StrategiesView.vue`、`views/BacktestView.vue`）。需求语义以
> `docs/features/requirements/current.md` §7.1（v2 FROZEN 2026-11-14）为准。
> 本文不写实现代码；模板内容、评分权重两项数据缺口（D-01/D-03）只给契约与工程默认，不猜具体名单。
> **口径修正（2026-11-15 用户裁决）**：门槛三组判定**不再使用「一手保证金公式推导」**，改为
> **交易所适当性分类的硬编码映射**（GATE_500K / GATE_100K / NO_GATE / UNKNOWN）；映射条目必须携带
> `source_url` / `effective_date` / `last_verified`。CTP / TQ / TDX 均不提供适当性分类，无官方 API，
> 映射由人工维护并留痕。R-22 / R-24 不受本次修正影响。

## 1. 背景与目标

一句话：把「流动性六档」换成「门槛三组（按交易所适当性硬编码映射）+ 散户组内排名」，把「内置策略」
换成「用户创建时 seed 的可编辑副本」，把「JSON + textarea 新建策略」换成「常用策略表单 /
自定义 CodeMirror6 + PARAM_SCHEMA」两条入口。

现状与目标的差距（代码事实）：

- `market.py:125-160` 六档 `HIGH/MEDIUM/TIER_100K/TIER_500K/LOW/UNKNOWN`，判定依据是近 20 日日均成交额；
  前端 `instrumentGroups.ts` 六组展示、默认 `HIGH+MEDIUM`。无散户资格、评分、排名、`NO_GATE`、适当性映射。
- 品种目录真相源：`backend/src/futures_trading/common/instrument_catalog.json`（当前 86 个期货品种，
  symbol 大小写混用，如 `IF` 与 `sc`）；`instrument_registry.py` 提供乘数/保证金率，**但本轮分组不读取这些字段**。
- `strategy_service.list_strategies` 只列 DB 用户策略；无默认副本、无 seed；回测弹窗固定
  「内置趋势策略（TREND_ATR）」（`BacktestView.vue:1016`）。
- `StrategiesView.vue` 新建弹窗为「名称 + 品种逗号输入 + schema JSON + 参数 JSON + 代码 textarea」；
  `frontend/package.json` 无 CodeMirror。
- `create_user` 与 `auth.bootstrap` 是两条用户创建入口；`scripts/seed/seed_e2e_user.py` 直接写
  `WebUser` 表（绕过服务层），是 seed 覆盖的第三个入口。

## 2. 不变量（设计必须始终成立，逐条可检验）

### 2.1 流动性与默认选择（R-20/R-21）

| ID | 不变量 |
|---|---|
| INV-B7-L01 | `GET /api/market/instruments` 的新分组字段对外只允许四个值：`GATE_100K` / `GATE_500K` / `RETAIL` / `UNKNOWN`；`NO_GATE` 只允许存在于数据层/服务层，任何 API 响应与前端 DOM 不得出现。 |
| INV-B7-L02 | 门槛组判定**只读适当性映射表**，不读取价格、成交额、乘数、保证金率或账户资金；映射条目必须同时具备非空 `gate_group`、`source_url`、`effective_date`、`last_verified`，任一缺失/非法 → 该品种 `UNKNOWN`（`reason=SOURCE_INVALID`），不得落入任一门槛组或散户组。 |
| INV-B7-L03 | 映射集合固定（symbol 规范化后）：`GATE_500K = {IF, IH, IC, IM, T, TF, TS, TL, SC}`；`GATE_100K = {I, P, A, B, M, Y, TA, OI, RM, PK, PX, PR, PF, NI, NR, LU, BC, EC, LC}`；`NO_GATE =` 已注册目录中**未被 GATE 两组命中**的其余普通商品（兜底规则）；未注册/无法归类/来源非法 → `UNKNOWN`。**不得用公式推导、不得按成交额或保证金反推门槛。** 兜底命中的新增品种必须计入 `unreviewed_symbols` 并告警（见 L14），不得静默视为已复核。 |
| INV-B7-L04 | 散户排名只在 `RETAIL`（内部 `NO_GATE`）组、且只在 `retail_score` 非空（有效）的品种内进行；排序键固定为 `(score DESC, symbol ASC)`，并列不共享名次，结果可复现。 |
| INV-B7-L05 | 名次档位固定：序位 1–20 → `HIGH`；21–40 → `MEDIUM`；41 及以后 → `LOW`。RETAIL 组内无有效分 → `UNKNOWN`，不参与排名。 |
| INV-B7-L06 | 非 RETAIL 且非 UNKNOWN 的门槛组（`GATE_100K`/`GATE_500K`）`retail_rank=null`、`retail_grade=null`、`retail_reason=NOT_ELIGIBLE`；`UNKNOWN` 的 `retail_reason` 取具体原因（`NO_SNAPSHOT/STALE/MAP_MISSING/MAP_UNAVAILABLE/SOURCE_INVALID/SOURCE_STALE/OPTION_EXCLUDED`）。即使其评分高于散户组，也不得进入高/中/低或默认集合。 |
| INV-B7-L07 | 默认勾选集合 = `{gate_group=RETAIL AND retail_grade ∈ {HIGH, MEDIUM}}`；前端与后端均不得硬编码品种名单或品种数量（禁止 `66`、禁止「所有 HIGH」）。 |
| INV-B7-L08 | 快照新鲜度：最新快照 `as_of` 与最近已完成交易日的差距超过阈值（默认 3 个交易日，配置项）时，所有品种按 `UNKNOWN` 输出（`reason=STALE`），默认集合为空；禁止用过期评分静默默认。交易日历不可用同样按 `STALE` 处理（fail-closed）。 |
| INV-B7-L09 | 同一响应内只能使用一个快照日期；响应必须带 `liquidity_meta.as_of / group_basis / gate_map_version / score_source / stale / stale_reason`，不允许把多日数据混排。 |
| INV-B7-L10 | 兼容期保留旧 `liquidity_tier` 六档字段（deprecated），语义不变（仍按旧成交额口径独立计算）；新字段独立计算。B7a 期间旧前端不改也能工作；B7b 后前端不得再以旧字段做分组展示。 |
| INV-B7-L11 | 快照生成幂等：同一 `(trade_date, symbol)` 重复执行不新增行；失败不得删除/覆盖上一已成功快照。 |
| INV-B7-L12 | 映射表是分组唯一真相源，带显式版本号 `gate_map_version`（日期+序号，如 `2026-11-15.1`）；代码常量与快照行必须记录同一版本，禁止运行时从外部接口/DB 临时推导分组。 |
| INV-B7-L13 | symbol 匹配前统一规范化（`upper()`，去首尾空白）；目录 `sc` 与映射 `SC`、`i` 与 `I` 必须命中同一条；响应展示保留目录原 symbol。大小写不一致不得导致 `UNKNOWN`。 |
| INV-B7-L14 | 覆盖校验：快照构建前比对「目录品种集合 ∩ 期货品种」与映射表。目录有、GATE 两组无 → 按兜底落 `NO_GATE`，同时计入批次 `unreviewed_symbols`（`status=PARTIAL`，维护日志列出）；symbol 未注册/无法归类 → `UNKNOWN`（`reason=MAP_MISSING`）并计入 `map_missing_count`；映射有、目录无（如当前目录无 `BC`）→ 不产生快照行，不视为错误；映射表整体加载/校验失败 → 全部 `UNKNOWN`（`reason=MAP_UNAVAILABLE`），`runs.status=FAIL`。 |
| INV-B7-L15 | 期权不纳入本轮：映射与快照只处理期货 symbol；若目录未来含期权（如 `IO/HO/MO`），一律 `UNKNOWN`（`reason=OPTION_EXCLUDED`），不得按标的期货的门槛推断。 |
| INV-B7-L16 | 每条映射的来源元数据必须满足：`source_url` 为交易所官方域名下的可访问页面（非聚合站/期货公司转载）；`effective_date ≤ 快照交易日`；`last_verified` 不得晚于当前时间；同一 `source_ref` 可被多条映射引用，但展开到快照行时逐行落库。 |
| INV-B7-L17 | 来源复核时效：`last_verified` 距今超过阈值（默认 365 天，配置项）→ 该映射视为过期，品种 `UNKNOWN`（`reason=SOURCE_STALE`），批次 `status` 至少 `PARTIAL`；禁止用过期映射静默分组。 |

#### 2.1.1 适当性映射契约（2026-11-15 用户裁决）

映射按「GATE 两组显式 + 其余兜底」组织：`GATE_500K` / `GATE_100K` 逐品种显式列出；
`NO_GATE` 是**已注册目录中未被 GATE 两组命中的其余普通商品**（规则兜底，不逐条枚举）；
`UNKNOWN` 只用于「映射缺失/无法归类」（symbol 未注册、映射表加载失败、来源元数据非法/过期）。
下表为**组级来源**，实现时展开到每个 GATE symbol 行；`NO_GATE` 兜底行按品种所属交易所取默认来源。

| gate_group | symbols（规范化大写；展开为逐行映射） | source_ref | 来源（交易所官方） | source_url | effective_date | last_verified |
|---|---|---|---|---|---|---|
| GATE_500K | IF, IH, IC, IM, T, TF, TS, TL | CFFEX-SUITABILITY | 中金所《交易者适当性制度管理办法》 | `http://www.cffex.com.cn/cn/ssxz/20191214/43081.html` | 2019-12-23 | 2026-11-15 |
| GATE_500K | SC | INE-SUITABILITY-CRUDE | 上期能源《期货交易者适当性管理细则》（原油） | `https://www.ine.cn/regulation/ineregulation/rules/202106/t20210611_812783.html` | 2021-06-11 | 2026-11-15 |
| GATE_100K | I, P, A, B, M, Y | DCE-SUITABILITY | 大商所《期货交易者适当性管理办法》 | `http://www.dce.com.cn/dce/content/2019/ywbf/6164869.html` | 2019-05-31 | 2026-11-15 |
| GATE_100K | TA, OI, RM, PK, PX, PR, PF | CZCE-SUITABILITY | 郑商所《期货交易者适当性管理办法》（2026 修订） | `https://www.czce.com.cn/cn/content_file/flfg/zcjywgz/ywbf/2026/5/42a51fa9e55a4982b0791ee367e624a2.pdf` | 2026-05-07 | 2026-11-15 |
| GATE_100K | NI | SHFE-SUITABILITY | 上期所《期货交易者适当性管理办法》（镍纳入特定品种） | `https://www.shfe.com.cn/regulation/exchangerules/otherrules/202508/t20250807_828511.html` | 2025-08-08 | 2026-11-15 |
| GATE_100K | NR, LU, BC, EC | INE-SUITABILITY-SPECIFIC | 上期能源《期货交易者适当性管理细则》（特定品种） | `https://www.ine.cn/regulation/ineregulation/rules/202106/t20210611_812783.html` | 2021-06-11 | 2026-11-15 |
| GATE_100K | LC | GFEX-SUITABILITY | 广期所《期货交易者适当性管理办法》（碳酸锂纳入特定品种） | `http://www.gfex.com.cn/gfex/ywbf/202206/c6d0cdf232594975ac6e2c7d777fc5a2.shtml` | 2022-06-06 | 2026-11-15 |
| NO_GATE | 其余普通商品（已注册目录中未被上述 GATE 命中的品种；兜底规则，不逐条枚举） | 按品种所属交易所取上表 source_ref（兜底行引用该所适当性办法「实行范围」） | 同上（这些品种未列入交易所适当性办法第二条实行范围） | 展开到逐行时填对应交易所 URL | 对应 source_ref 的 effective_date | 2026-11-15 |

规则：

- `SC` 与目录 `sc`、`I` 与 `i` 等大小写差异由 `upper()` 规范化消解；映射键一律大写。
- `BC` 在映射中（GATE_100K）但当前目录无此 symbol → 不产生快照行；未来目录出现即自动生效。
- 目录新增品种且未被 GATE 命中 → 按兜底落 `NO_GATE`，但必须计入批次 `unreviewed_symbols` 并令
  `status=PARTIAL`，由维护人复核是否应升级为 GATE；只有「未注册 symbol / 无法归类 / 映射整体不可用」
  才落 `UNKNOWN`（`MAP_MISSING`）。
- 期权（如未来目录出现 `IO/HO/MO` 等）不纳入本轮 → `UNKNOWN`（`OPTION_EXCLUDED`），不按标的期货门槛推断。
- `last_verified` 是人工复核日期，不是规则发布日期；维护脚本/批次必须校验其不晚于当天且未过期（L17）。
- `effective_date` 以「该品种进入该适当性分类」的公告日为准；上表给的是规则办法实施日，实现批需按
  品种纳入公告细化行级覆盖（例：镍 2026-03-20 纳入特定品种、碳酸锂 2026-06-18 纳入特定品种）；
  找不到单独公告时用办法实施日并在映射行备注，不得填当天日期充数。
- `NO_GATE` 行同样必须带来源字段（引用该品种所属交易所的适当性办法），语义是「该交易所适当性办法
  第二条的实行范围未包含该品种」；不得以空来源表示「无需来源」。
- 设计页仅承载来源与口径；实现批必须逐条填 URL 并跑可访问性抽检，禁止以本页表格代替可执行数据。


### 2.2 默认策略副本（R-22）

| ID | 不变量 |
|---|---|
| INV-B7-S01 | 默认副本只在「创建用户」事务内 seed；登录、列表、详情、回测、实例启动等任何读取路径不得触发 seed（禁止 lazy seed）。 |
| INV-B7-S02 | seed 幂等：`(owner_id, source_template_key)` 部分唯一索引；同一用户重复 seed 返回已有副本，不新增行、不覆盖用户编辑。 |
| INV-B7-S03 | seed 失败即用户创建整体回滚（5xx）；不得留下「用户已存在但无默认副本」的半成品。 |
| INV-B7-S04 | 副本必须是 `type='USER'`、`owner_id=本人`、`source_template_key` 非空；可编辑/保存新版本、可删除、可作为回测输入、可创建并启动实例（仍受配额/账号/R-10/风控约束）。 |
| INV-B7-S05 | 删除副本后，刷新/重新登录/任何读取路径都不重建；`web_users.default_strategy_seeded_at` 只增不改，作为「已 seed」审计标记。 |
| INV-B7-S06 | 模板单一真相源是后端模板注册表（常量模块 + 可选 DB 覆盖属非目标）；前端不得内置模板 code/schema/清单，常用策略清单必须来自 `GET /api/strategies/templates`。 |
| INV-B7-S07 | 已有用户迁移一次性为现存用户 seed 副本；迁移幂等（`NOT EXISTS`/唯一索引），不覆盖同名或其他用户策略、不检查配额、失败整体回滚。 |
| INV-B7-S08 | 用户创建入口收敛：`user_service.create_user`、`auth.bootstrap`、E2E seed 脚本三条路径必须走同一 seed 服务函数；新增第四入口必须显式登记，否则验收视为遗漏。 |
| INV-B7-S09 | 用户删除级联删除其策略/版本/实例（现有 FK CASCADE）不变；同名用户重建属于新用户，重新 seed 合规。 |

### 2.3 新建策略双入口（R-24）

| ID | 不变量 |
|---|---|
| INV-B7-C01 | 新建弹窗必须有「常用策略 / 自定义策略」二选一；常用策略只渲染表单（名称/品种/参数），无代码编辑器、无 JSON 控件。 |
| INV-B7-C02 | 自定义策略使用 CodeMirror 6 代码编辑器；参数值表单由 `PARAM_SCHEMA` 渲染；新建弹窗内不得出现 JSON textarea 或 JSON 粘贴入口。 |
| INV-B7-C03 | 参数值表单标签只取 schema 的 `label`/`title`；新建路径（常用与自定义）每个 schema 字段必须有非空 `label` 或 `title`，否则后端 422 `PARAM_SCHEMA_LABEL_REQUIRED`（`risk` 保留键除外）。 |
| INV-B7-C04 | 常用策略创建 body 只含 `template_key/name/universe/params`，code 与 params_schema 由服务端从模板注入；`template_key` 与 `code` 同传 → 422 `TEMPLATE_CODE_CONFLICT`。 |
| INV-B7-C05 | 模板 key 非法/禁用 → 422 `TEMPLATE_NOT_FOUND` / `TEMPLATE_DISABLED`；不得回退到「内置策略」或前端内置模板。 |
| INV-B7-C06 | 旧创建契约（直接 `code + params_schema + params`）继续可用（自定义策略与历史脚本）；返回体新增 `source_template_key`（直接创建为 null）。 |
| INV-B7-C07 | 回测新建的策略下拉只列本人用户策略（默认选中本人默认副本），不再提供只读内置策略入口；后端 `strategy_id=null` 的内置回测契约保持不变（扫描与历史任务不受影响）。 |
| INV-B7-C08 | 同名策略/重复提交沿用现有 F-102 重复窗口与配额；seed 的默认副本不占用「新建」重复窗口判定。 |

## 3. 数据模型（需要 migration）

> 本设计**需要 migration**。以下只给列/索引/约束契约，实现由 backend 决定 SQL 细节。

### 3.1 `instrument_liquidity_snapshots`（新表，按交易日快照，只增）

| 列 | 类型 | 空 | 说明 |
|---|---|---|---|
| `id` | bigint PK | 否 | 自增 |
| `trade_date` | date | 否 | 快照归属交易日（本地日期） |
| `symbol` | varchar(16) | 否 | 品种代码（目录原样，大小写保留） |
| `gate_group` | varchar(16) | 否 | 内部值：`GATE_100K/GATE_500K/NO_GATE/UNKNOWN`；API 序列化层把 `NO_GATE` 译为 `RETAIL` |
| `gate_map_version` | varchar(32) | 否 | 映射版本（如 `2026-11-15.1`），同批次所有行一致 |
| `gate_source_ref` | varchar(32) | 否 | 来源引用（如 `CFFEX-SUITABILITY`）；`UNKNOWN` 行填实际原因来源或 `N/A` |
| `gate_source_url` | text | 否 | 来源 URL；`UNKNOWN` 行填 `N/A`（映射缺失/整体不可用无来源） |
| `gate_effective_date` | date | 是 | 来源规则生效日；`UNKNOWN` 行可为空 |
| `gate_last_verified` | date | 是 | 人工复核日；`UNKNOWN` 行可为空 |
| `retail_score` | numeric(28,6) | 是 | 散户组评分；null = 无有效分 |
| `retail_rank` | int | 是 | 仅 RETAIL 且有分时有值 |
| `retail_grade` | varchar(8) | 是 | `HIGH/MEDIUM/LOW/UNKNOWN`；非 RETAIL 为 null |
| `retail_reason` | varchar(24) | 否 | `TOP20/RANK_21_40/RANK_BEYOND_40/NO_SCORE/NOT_ELIGIBLE/STALE/NO_SNAPSHOT/MAP_MISSING/MAP_UNAVAILABLE/SOURCE_INVALID/SOURCE_STALE/OPTION_EXCLUDED` |
| `legacy_tier` | varchar(16) | 否 | 旧六档兼容值（`HIGH/MEDIUM/TIER_100K/TIER_500K/LOW/UNKNOWN`） |
| `score_source` | varchar(32) | 否 | 评分来源标识（工程默认 `avg_turnover_20d`） |
| `created_at` | timestamptz | 否 | 写入时间 |

约束/索引：`unique(trade_date, symbol)`；`index(trade_date)`；`check(gate_group in (...))`；
`check(retail_grade is null or retail_grade in ('HIGH','MEDIUM','LOW','UNKNOWN'))`。

### 3.2 `instrument_liquidity_runs`（新表，批次可观测）

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | bigint PK | |
| `trade_date` | date unique | 批次归属交易日 |
| `status` | varchar(16) | `OK/PARTIAL/FAIL`（存在 `MAP_MISSING/SOURCE_INVALID/SOURCE_STALE/UNREVIEWED` 即至少 `PARTIAL`） |
| `gate_map_version` | varchar(32) | 本批次使用的映射版本 |
| `total` | int | 目录品种总数（期货） |
| `mapped_count` | int | 命中非 `UNKNOWN` 的映射行数 |
| `unknown_count` | int | `UNKNOWN` 总数（含映射缺失/来源非法/来源过期/期权排除） |
| `map_missing_count` | int | 未注册/无法归类的品种数 |
| `source_invalid_count` | int | 来源元数据缺失/非法/过期的品种数 |
| `unreviewed_count` | int | 兜底落 `NO_GATE` 但未经 GATE 映射复核的新增品种数（>0 → `PARTIAL`） |
| `unreviewed_symbols` | text/jsonb | 上述 symbol 清单（便于维护，不含凭证） |
| `started_at` / `finished_at` | timestamptz | |
| `error` | text null | 失败摘要（不含凭证） |

### 3.3 `strategies.source_template_key`（新列）

- `varchar(64) NULL`；用户直接创建为 null；seed/常用策略创建写入模板 key。
- 部分唯一索引：`(owner_id, source_template_key) WHERE source_template_key IS NOT NULL`。
  用于 seed 幂等与「一个用户同一模板最多一份副本」。用户删除后可再次通过常用策略入口主动创建同模板策略
  （此时属于用户主动创建，应先判断是否需要放宽唯一索引；推荐：常用策略创建也写 `source_template_key`，
  且唯一索引冲突返回 409 `TEMPLATE_INSTANCE_EXISTS`，提示「你已有该模板策略」）。
- 列表/详情响应增加 `source_template_key`，前端据此显示「默认」tag；不新增 `SYSTEM` 类型。

### 3.4 `web_users.default_strategy_seeded_at`（新列）

- `timestamptz NULL`；seed 成功时写入；删除副本不清空（保留「曾 seed」证据，防误重建）。
- 迁移为已有用户回填为迁移执行时刻（仅对成功 seed 的用户）。

### 3.5 数据保留

- 快照表保留最近 250 个交易日（maintenance 顺带清理更旧行）；清理失败只告警，不影响读取。
- 不覆盖/删除历史行情 Parquet；快照是派生数据，可重建。

## 4. API 契约

### 4.1 `GET /api/market/instruments`（扩展，向后兼容）

新增每个品种字段：

| 字段 | 类型 | 空值口径 | 说明 |
|---|---|---|---|
| `liquidity_group` | string | `UNKNOWN` | 对外四值；`NO_GATE` 已译为 `RETAIL` |
| `liquidity_as_of` | string(date) | null | 该品种所属快照交易日 |
| `gate_source_ref` | string | null | 来源引用（如 `CFFEX-SUITABILITY`）；`UNKNOWN` 或库内 `N/A` 一律序列化为 null |
| `retail_score` | string(decimal) | null | 散户组评分 |
| `retail_rank` | int | null | 散户组内序位 |
| `retail_grade` | string | null | `HIGH/MEDIUM/LOW/UNKNOWN`；非 RETAIL 为 null |
| `retail_reason` | string | — | 前端映射中文原因，不直接展示 key |
| `liquidity_tier` | string | — | **deprecated 兼容**，语义不变 |

顶层新增：

```json
{
  "liquidity_meta": {
    "as_of": "2026-11-14",
    "group_basis": "exchange_suitability",
    "gate_map_version": "2026-11-15.1",
    "gate_map_verified_at": "2026-11-15",
    "score_source": "avg_turnover_20d",
    "stale": false,
    "stale_reason": null
  }
}
```

规则：快照表为空/查询失败/过期 → 200 返回全部品种 `liquidity_group=UNKNOWN`、
`liquidity_meta.stale=true`、`stale_reason=NO_SNAPSHOT|STALE|CALENDAR_UNAVAILABLE`；不得 500，
也不得静默回退旧六档作为新分组。映射缺失/来源非法/来源过期 **不是** `stale`（快照本身新鲜），
对应品种 `retail_reason=MAP_MISSING|SOURCE_INVALID|SOURCE_STALE`，组为 `UNKNOWN`；映射表整体
不可用才置 `stale_reason=MAP_UNAVAILABLE` 并全部 `UNKNOWN`。
`gate_map_verified_at` = 本快照内所有有来源映射行的 `last_verified` 最小值（最旧复核日），
前端不展示，仅验收/运维对账用。

### 4.2 `GET /api/strategies/templates`（新）

登录即可读；返回 enabled 模板元数据，**不返回 code**（避免暴露内核代码与体积）：

```json
{
  "templates": [{
    "key": "DEFAULT_TREND_ATR",
    "name": "默认趋势策略",
    "description": "趋势跟踪 + ATR 仓位/止损；可编辑副本",
    "params_schema": {
      "fast_window": {"type": "int", "label": "快速均线窗口", "default": 12, "min": 2},
      "slow_window": {"type": "int", "label": "慢速均线窗口", "default": 34, "min": 3},
      "atr_window":  {"type": "int", "label": "ATR 窗口", "default": 18, "min": 2},
      "stop_multiplier": {"type": "float", "label": "止损 ATR 倍数", "default": 2, "min": 0.5, "step": 0.1}
    },
    "default_params": {"fast_window": 12, "slow_window": 34, "atr_window": 18, "stop_multiplier": 2},
    "default_universe": ["rb"],
    "supported_intervals": ["15m", "60m"]
  }]
}
```

路由顺序：必须注册在 `GET /api/strategies/{strategy_id}` 之前（FastAPI 按注册顺序匹配）。

### 4.3 `POST /api/strategies`（扩展两种模式）

| 模式 | body | 行为 |
|---|---|---|
| 常用策略 | `{name, universe, template_key, params}` | 服务端取模板 code/schema/default_params；params 与 schema 合并校验；写 `source_template_key`；返回详情 |
| 自定义策略 | `{name, universe, code, params_schema, params}` | 沿用现有契约；新增 schema label 校验；`source_template_key=null` |

错误码：`TEMPLATE_NOT_FOUND`/`TEMPLATE_DISABLED`/`TEMPLATE_CODE_CONFLICT`/`TEMPLATE_INSTANCE_EXISTS`（409）/
`PARAM_SCHEMA_LABEL_REQUIRED`/`PARAM_UNKNOWN_KEY`（均为 422，`detail={code,message,context}`）。

### 4.4 策略列表/详情响应

新增 `source_template_key: string|null`。其余字段不变；`type` 继续为 `USER`（不新增 `SYSTEM` 副本）。

### 4.5 用户创建（内部契约，不改 HTTP 入参）

`POST /api/users`、`POST /api/auth/bootstrap` 的响应体不变；内部在同一事务内调用
`seed_default_strategy(session, user)`。seed 失败 → 事务回滚，返回 5xx（bootstrap 失败即系统未初始化）。

## 5. 前端交互

### 5.1 品种选择器（回测新建 + 扫描共用 `buildInstrumentTree`）

- 只出现三组 + 数据不足组：`10 万门槛（N）`、`50 万门槛（N）`、`散户可做（N）`、`数据不足（N）`；
  空组不显示。`NO_GATE`、`HIGH/MEDIUM/LOW/TIER_*` 不得出现在标题/叶子/tooltip。
- 散户组叶子标签追加评级徽标：`高` / `中` / `低`；10/50 组叶子标注「不参与默认排名」。
- 叶子 tooltip 显示原因（中文）：`散户组第 3 名 · 评分 123.45 亿` / `散户组第 25 名` /
  `评分数据缺失` / `不参与默认排名` / `快照过期（2026-11-10）` / `门槛映射缺失（请联系管理员）` /
  `门槛来源待复核` / `期权暂不纳入本轮分组`。
- 默认勾选 = 散户组高 + 中；`liquidity_meta.stale=true` 时默认空，并在树上显示
  「流动性数据不可用（原因），请手动选择」的可关闭提示。
- 组标题勾选 = 组内全选（沿用 `n-tree-select` 级联）；手动可勾任意品种。
- 前端不得展示 `source_url` / `effective_date` / `last_verified` 原值；审计信息只在后端快照表与验收证据中。

### 5.2 新建策略弹窗（`StrategiesView`）

```
[新建策略]
  入口（必选，默认常用）: (•) 常用策略   ( ) 自定义策略
  常用:
    策略模板 [下拉：来自 /templates]
    策略名称 [默认=模板名，可改]
    品种     [n-tree-select 多选，三组树；不再逗号输入]
    参数     [PARAM_SCHEMA → 表单；label 中文；数字/布尔/枚举控件]
  自定义:
    策略名称
    品种     [同上]
    参数定义 [结构化行：显示名称(label, 必填) / 类型 / 默认值 / 最小值 / 最大值；
             每行可增删；不出现 JSON 文本域]
    策略代码 [CodeMirror 6（Python 高亮），默认空模板注释]
```

- 常用策略模式 DOM 中不得存在代码编辑器/JSON textarea；自定义模式代码框为 CodeMirror，
  不是 `<textarea>`。
- 自定义模式的「参数定义」允许展示技术标识（变量名）供写代码使用，但**参数值表单**（新建/回测/实例）
  只显示 label；验收以参数值表单与回测弹窗为准。
- 提交成功沿用现有「跳转详情」；失败错误留在弹窗内（中文），不关闭弹窗。
- 参数校验在前端先做（数字范围、label 非空、必填），非法不发请求；后端仍独立校验。

### 5.3 回测新建弹窗

- 策略下拉 = 本人用户策略列表；默认选中 `source_template_key='DEFAULT_TREND_ATR'` 的副本，
  没有则选列表第一条；下拉不再有「内置趋势策略（TREND_ATR）」。
- 策略列表为空：显示「暂无策略，请先在策略库创建」并禁用提交；不提供内置入口。
- 选中策略后按版本 `params_schema` 渲染参数表单（现有 `buildParamFields`，label 优先）。
- 扫描弹窗仍走内置内核（R-11.8 既有行为）；只共享品种树分组，不共享策略下拉。

### 5.4 策略库列表/详情

- 默认副本显示 `默认` tag；删除确认文案追加「删除后不会自动重建，如需请手动新建」。
- 详情页「编辑源码 / schema」保留（R-01 缺口不在本批）；但新建入口不再暴露 JSON schema 文本域。

### 5.5 前端依赖

新增 `codemirror`、`@codemirror/lang-python`（最小集，按需引入；不引入主题包则用内置默认主题）。
`frontend/package-lock.json` 必须更新并提交；前端容器挂载 workspace，无需重建后端镜像。

## 6. 失败路径（逐步 fail-closed，禁止静默降级）

### 6.1 流动性

| 场景 | 行为 |
|---|---|
| 快照表为空 | `/instruments` 200，全部 `UNKNOWN` + `stale_reason=NO_SNAPSHOT`；默认集合空；前端提示手动选择 |
| 快照查询异常/DB 不可用 | 同上（不 500）；日志 ERROR；不得回退实时计算作为新分组（旧 `liquidity_tier` 兼容字段可回退实时计算，仅旧字段） |
| 最新快照过期 | 全部 `UNKNOWN` + `STALE`；默认空；前端提示 as_of |
| 交易日历不可用 | 按 `STALE`（`CALENDAR_UNAVAILABLE`）；不得猜「今天是不是交易日」 |
| 映射表加载/校验失败（代码异常/版本缺失） | 全部 `UNKNOWN` + `MAP_UNAVAILABLE`；`runs.status=FAIL`；读取端 200 不 500；默认空 |
| 目录新增品种、未被 GATE 命中 | 按兜底落 `NO_GATE`；计入 `unreviewed_symbols`、批次 `PARTIAL`；维护日志列出，不阻断交易 |
| symbol 未注册/无法归类 | 该品种 `UNKNOWN` + `MAP_MISSING`；其他品种正常；批次 `PARTIAL` |
| 映射行来源字段缺失/非法（空 URL、非官方域名、effective_date 未来、last_verified 未来） | 该品种 `UNKNOWN` + `SOURCE_INVALID`；`source_invalid_count+1`；不进入任何组 |
| `last_verified` 超过复核阈值 | 该品种 `UNKNOWN` + `SOURCE_STALE`；批次 `PARTIAL`；生成告警，不静默沿用 |
| 映射有、目录无（如 `BC`） | 不产生快照行；不算错误；映射保留，目录出现即生效 |
| 散户组有分品种 < 1 | 无排名；全部 `NO_SCORE`/`UNKNOWN`；默认空 |
| 评分并列 | 按 `(score DESC, symbol ASC)` 固定序位；不共享名次；单测锁定 |
| 快照生成失败 | 保留上一快照；`instrument_liquidity_runs.status=FAIL`；维护日志 ERROR；读取端按新鲜度判定 |
| 目录含期权 symbol | `UNKNOWN` + `OPTION_EXCLUDED`；不得按标的期货推断门槛 |
| symbol 大小写与映射不一致 | 规范化后命中，正常分组；不得因大小写产生 `UNKNOWN` 或重复行 |
| 重复生成同日快照 | upsert 幂等；不产生重复行；不修改历史交易日快照 |
| 读取端遇到旧快照（无 gate 来源列） | 该快照按 `MAP_UNAVAILABLE` 处理（全部 `UNKNOWN`），不猜分组；重新生成后恢复 |
| 旧前端读不到新字段 | 继续使用 `liquidity_tier`（兼容期）；B7b 后旧字段删除另立批次 |
| 新前端遇到旧后端（无新字段） | 显示「分组数据不可用」并允许手动选择；禁止把旧六档映射成三组展示 |

### 6.2 默认策略副本

| 场景 | 行为 |
|---|---|
| seed 抛错（模板加载/DB） | 用户创建整体回滚；5xx；不写用户行、不写策略行 |
| 并发创建同一用户（重试） | 唯一索引兜底；捕获冲突后返回已有副本；不重复插入 |
| 已有用户迁移时已有同模板副本 | 跳过该用户；不覆盖；记录迁移日志计数 |
| 迁移中某用户插入失败 | 整个 migration 事务回滚；不允许部分用户已 seed、部分未 seed |
| 默认模板被禁用/缺失 | 启动时校验模板注册表；至少一个默认模板可用，否则进程启动失败（fail-fast），不静默创建空模板 |
| 用户删除副本 | 无实例可删；有实例 409；有回测引用时按 §10 风险 1 裁决 |
| 删除后重新登录/刷新 | 不重建；`default_strategy_seeded_at` 保持；列表为空即空 |
| E2E seed 脚本创建用户 | 与 `create_user` 同一 seed 服务；若脚本只建 admin 测试账号，也必须有副本（回测默认依赖） |
| bootstrap 首个管理员 seed 失败 | bootstrap 返回 5xx；系统保持零用户；修复后重试可成功 |

### 6.3 新建策略

| 场景 | 行为 |
|---|---|
| 常用策略模板列表接口失败 | 常用入口显示错误 + 重试；自定义入口仍可用；禁止前端内置模板兜底 |
| `template_key` 不存在/禁用 | 422；弹窗保留；不写策略 |
| `template_key` 与 `code` 同传 | 422 `TEMPLATE_CODE_CONFLICT`；不写策略 |
| 同模板副本已存在（用户主动再建） | 409 `TEMPLATE_INSTANCE_EXISTS`；提示已有该模板策略 |
| schema 字段缺 label/title | 422 `PARAM_SCHEMA_LABEL_REQUIRED`；返回缺失字段 key 列表（仅错误体，不在成功 UI 展示 key） |
| params 含 schema 外键（新建路径） | 422 `PARAM_UNKNOWN_KEY`；`risk` 例外（系统保留） |
| 自定义代码语法/导入白名单失败 | 422 中文错误（现有 `validate_strategy_code`）；弹窗保留 |
| CodeMirror 依赖加载失败 | 自定义入口禁用并提示；常用策略仍可用；禁止降级为 textarea/JSON |
| 提交中重复点击 | 沿用 F-102 重复窗口；前端按钮 loading，不重复发请求 |
| 常用策略参数类型/范围非法 | 前端先拦截（不发请求）；后端仍 422 |

## 7. 影响面与改动顺序

### 7.1 后端（B7a）

1. 新模块承载流动性：`trading/application/instrument_gate_map.py`（**显式映射表 + 来源元数据 +
   `gate_map_version` + 覆盖/时效校验**）、`trading/application/liquidity.py`（快照读取、组判定、
   排名、缓存、`NO_GATE→RETAIL` 序列化）；快照构建放 `trading/application/liquidity_snapshot.py` +
   `scripts/data/build_liquidity_snapshot.py`。`router/market.py` 只做组装与兼容字段，不再承载分组规则。
   组判定只查映射；评分部分仍按既有成交额口径（`score_source` 留痕），**两件事在代码上分离**，
   禁止把评分公式或保证金公式混入分组函数。
2. 映射校验工具：`scripts/data/verify_gate_map.py`（或 `scripts/agent/` 下等价脚本）做三件事：
   ① 覆盖比对（目录期货 symbol vs GATE 映射，输出 `unreviewed_symbols` 与未注册 `MAP_MISSING` 清单）；② 来源字段完整性与
   `source_url` 官方域名白名单/HTTP 可访问性抽检；③ `last_verified` 时效检查。脚本失败不阻断交易，
   但快照批次 `status` 至少 `PARTIAL`，并输出可验收 JSON。
3. `trading/infrastructure/persistence/models.py` + migration：§3 四组结构；`scripts/agent/regression-mig.txt`
   与 `backend/tests/persistence/` 新增迁移测试。
4. 模板注册表：`trading/application/default_strategies.py`（模板 key/name/code/params_schema/default_params/
   universe/supported_intervals）；启动校验默认模板存在。
5. `user_service.create_user` + `router/auth.py::bootstrap` + `scripts/seed/seed_e2e_user.py` 统一调用
   `seed_default_strategy`；`strategy_service` 新增 seed 函数（同事务、幂等、审计 `strategy.seed_default`）。
6. `strategy_service.create_strategy` 支持 `template_key` 模式（服务端注入 code/schema）与 schema label 校验；
   `_strategy_brief/_strategy_dict` 增加 `source_template_key`。
7. `router/strategies.py`：新增 `GET /templates`（放在 `/{strategy_id}` 之前）、`StrategyCreate` 增加可选
   `template_key`；错误码映射。
8. `processes/maintenance.py`：核心维护成功后调用流动性快照脚本；失败只记 `liquidity=FAIL`，不阻断交易；
   汇总日志透出状态（沿用 roll_map 的 status-json 风格），并包含 `map_version / mapped / unknown /
   map_missing / source_invalid` 计数。
9. `scripts/agent/regression-r1a.txt` / `r1b.txt` / `regression-mig.txt` 同步新增测试文件。

### 7.2 前端（B7b）

1. `api/market.ts` 类型扩展；`lib/instrumentGroups.ts` 重写为三组 + 评级 + 默认 + 原因文案；
   `tests/instrument_groups.spec.ts` 改为 45 品种夹具（20/20/5），另加 `GATE_500K/GATE_100K/
   NO_GATE/UNKNOWN` 与大小写（`SC`/`sc`）用例；夹具不硬编码 86/66 总数。
2. `BacktestView.vue`：品种树默认/评级/tooltip/stale 提示；策略下拉默认副本、移除内置项；
   更新 `backtest.spec.ts` 的「内置趋势策略」断言（改为默认副本）。
3. `api/strategies.ts`：`templates()`、`create` 支持 `template_key`、类型增加 `source_template_key`。
4. `views/StrategiesView.vue`：双入口新建弹窗；常用模板表单；自定义 CodeMirror + 参数定义；
   列表默认 tag + 删除文案。
5. 新增 `components/CodeEditor.vue`（CodeMirror6 封装，v-model、只读、Python 语言）。
6. `lib/paramsSchema.ts`：新增「schema 定义行 → schema 对象」纯函数（禁止 JSON 文本）；
   参数表单 label 规则不变（历史策略缺 label 仍回退 key，但新建路径后端强制 label）。
7. `package.json`/lockfile：CodeMirror 依赖。
8. 测试：Vitest（instrumentGroups/paramsSchema/新建弹窗纯逻辑）+ E2E（新增 `b7_strategy_create.spec.ts`、
   `b7_liquidity_groups.spec.ts`，更新受影响 spec）；`npx vue-tsc -b`。

### 7.3 文档（收口，由 product 执行）

`docs/features/market.md`、`backtest.md`、`strategies.md`、`requirements/current.md`（delta）与
`docs/agents/backend.md`/`frontend.md` 的重复劳动预警。本设计页闭环后删除（git 保留）。

## 8. 批次划分（可独立验收、可独立开会话执行）

> 每批硬约束流程沿用项目惯例：实现前 1 页设计 → 只改本批范围 → 受影响测试 + R1 + R0 一次 →
> reviewer 只审本批 diff → 最多 2 轮修复。每批可独立验收、可独立开会话执行。

### B7a：后端契约、迁移与数据管道

| 项 | 内容 |
|---|---|
| 范围 | **适当性映射表（GATE 两组显式 + NO_GATE 兜底 + 来源元数据 + 版本）与校验脚本**；流动性快照表/构建/读取/API 新字段；策略模板注册表与 `/templates`；`template_key` 创建；schema label 校验；用户创建 seed（三条入口）；已有用户迁移；维护任务接入 |
| 依赖 | 无（新增字段向后兼容；旧前端继续读 `liquidity_tier`）；映射来源页面为外部依赖，不可访问时按 `SOURCE_INVALID` 处理并记 BLOCKED 证据，不阻塞其余品种 |
| 必须守住 | INV-B7-L01～L17、S01～S09、C04～C06、C08 |
| 交付物 | migration + 迁移测试；pytest 定向（gate_map/liquidity/strategy_service/user_service/strategies_router/market_router/migration）；**映射表导出证据**（GATE 行逐条 symbol / gate_group / source_ref / source_url / effective_date / last_verified + NO_GATE 兜底规则与各所默认来源）；**覆盖与来源校验脚本输出**（GATE 命中集合、`unreviewed_symbols`、未注册 `MAP_MISSING`、官方域名抽检、时效检查）；`GET /instruments` 真实响应证据（三组 + UNKNOWN 计数，**不预设具体数字**）；seed/迁移 SQL 证据；ruff/mypy |
| 门禁 | 受影响 pytest + R1 + R0 一次；MIG 全绿 |
| 独立验收 | 后端 API + DB + 迁移 + 映射表可独立判定；不需要前端新 UI |

### B7b：前端交互与兼容收口

| 项 | 内容 |
|---|---|
| 范围 | 三组品种树/评级/默认/stale 提示；回测默认副本、移除内置入口；新建双入口、模板表单、CodeMirror6、结构化参数定义；前端测试与 E2E；lockfile |
| 依赖 | B7a（新字段与 `/templates` 已上线） |
| 必须守住 | INV-B7-L01（DOM 无内部 key）、L07、L08（前端提示）、L16（前端不展示来源原值）、C01～C03、C07 |
| 交付物 | `npx vue-tsc -b`；Vitest 定向（含 `GATE_*`/`NO_GATE`/`UNKNOWN`/大小写夹具）；E2E 新增/更新（常用创建、自定义创建、无 JSON、默认副本回测、三组默认勾选、映射缺失原因提示）；页面截图证据；受影响旧 E2E 同步 |
| 门禁 | 前端定向 + `vue-tsc` + 指定 E2E；后端 R1/R0 由 B7a 或批次收口统一跑一次 |
| 独立验收 | 真实页面 + 真实后端；不依赖 B7a 之外的未完成项 |

## 9. 验收标准（供 test 消费）

> 鉴权按 `docs/agents/test.md` 的验收鉴权流程登录（凭据只引用 `.env` 变量，不写入证据）。
> 证据目录建议 `backend/data/acceptance/2026MMDD/b7a|b7b/`。

### 9.1 流动性（R-20/R-21）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B7-01 | 纯函数夹具：散户组 45 个品种（分数递增），另放 2 个 10/50 组高分品种 | 1–20 HIGH、21–40 MEDIUM、41–45 LOW；高分组品种不进入 HIGH/MEDIUM；默认集合 = 20+20 | pytest 输出 + 夹具文件 |
| W-B7-02 | 映射精确集合单测（symbol 规范化后）：`GATE_500K`、`GATE_100K`、兜底 `NO_GATE`、未注册注入品种 | `GATE_500K` 恰为 `{IF,IH,IC,IM,T,TF,TS,TL,SC}`；`GATE_100K` 恰为 `{I,P,A,B,M,Y,TA,OI,RM,PK,PX,PR,PF,NI,NR,LU,BC,EC,LC}`；`BC` 因目录缺失不产生行；未被 GATE 命中的目录品种落 `NO_GATE`（兜底）且计入 `unreviewed_symbols`；未注册 symbol 落 `UNKNOWN`；**分组模块不读取价格/成交额/乘数/保证金率**（代码扫描无相关引用） | pytest + `grep` 扫描输出 |
| W-B7-03 | 并列分数：同分 3 个品种 | 按 symbol 升序排位；不共享名次；重复运行结果一致 | pytest 两次结果 diff 为空 |
| W-B7-04 | 真实 `GET /api/market/instruments`（登录） | 每条有 `liquidity_group` 四值之一；响应体全文无 `NO_GATE`；无 `required_margin` 字段；`liquidity_meta.gate_map_version` 存在 | `curl` 响应落盘 + `grep -c NO_GATE = 0` |
| W-B7-05 | 统计真实目录品种三组 + UNKNOWN 计数（与 `runs` 表对账） | 计数总和 = 目录期货品种总数；三组 + UNKNOWN 与 `instrument_liquidity_runs` 的 `total/mapped_count/unknown_count` 一致；**不预设具体数字**；UNKNOWN 不落入任一组 | 统计脚本 JSON + SQL |
| W-B7-06 | 旧字段兼容：同一响应读 `liquidity_tier` | 值仍为旧六档之一；B7a 后旧前端（instrumentGroups 旧代码）仍可分组 | curl + 前端旧单测仍绿 |
| W-B7-07 | 删除/清空快照后调用 `/instruments` | 200；全部 `UNKNOWN`；`stale=true`；默认集合空；无 500 | pytest + 真实 API |
| W-B7-08 | 快照过期（as_of 往前 5 个交易日） | 全部 `UNKNOWN` + `STALE`；默认空；前端提示 | pytest + 页面截图 |
| W-B7-09 | 重复执行快照构建两次 | `(trade_date,symbol)` 行数不变；max(trade_date) 不变；无重复 | SQL before/after |
| W-B7-10 | 前端品种树（回测新建 + 扫描） | 仅三组 + 数据不足；标题含计数；叶子评级徽标；DOM 不含 `NO_GATE/TIER_/HIGH/MEDIUM/LOW` 作为展示文本 | 真实浏览器 DOM 断言 + 截图 |
| W-B7-11 | 新建回测默认勾选 | 集合 = 散户组高+中（与 API 计算一致）；手动全选可选 | E2E + 请求 payload 断言 |
| W-B7-12 | 代码扫描 | `frontend/src` 无 `66` 硬编码流动性数量、无 `HIGH+MEDIUM` 旧默认；后端分组模块无保证金/成交额推导分组 | `grep` 证据 |

> W-B7-35 起为**适当性映射专项**（编号跳段以保持既有 13–34 稳定）。

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B7-35 | 遍历映射表逐行检查来源元数据 | 每行 `source_url` 非空且属于官方域名白名单（cffex/ine/shfe/dce/czce/gfex）；`effective_date`、`last_verified` 非空且不晚于当天；缺任一项的夹具行 → `UNKNOWN` + `SOURCE_INVALID` | 校验脚本 JSON + pytest |
| W-B7-36 | 覆盖校验：目录集合 vs 映射表；注入一个目录新增品种 + 一个未注册 symbol | 默认数据下 GATE 集合与映射一致；新增品种落 `NO_GATE` 且 `unreviewed_count=1`、`runs.status=PARTIAL`、日志列出；未注册 symbol 落 `UNKNOWN` + `MAP_MISSING`；`BC` 无快照行且不算缺失 | pytest + 脚本输出 + SQL |
| W-B7-37 | 大小写规范化：`sc`/`SC`、`i`/`I` 各一组夹具 | 命中同一 `gate_group`；不产生重复快照行/重复叶子；响应展示目录原 symbol | pytest + API JSON |
| W-B7-38 | 注入映射表加载异常（或 `gate_map_version` 缺失） | 全部 `UNKNOWN` + `MAP_UNAVAILABLE`；`runs.status=FAIL`；API 200；默认空；日志 ERROR | pytest + API |
| W-B7-39 | 时效：把某条映射 `last_verified` 改为 400 天前 | 该品种 `UNKNOWN` + `SOURCE_STALE`；同批其他品种不受影响；`runs.status=PARTIAL`；`source_invalid_count≥1` | pytest + SQL |
| W-B7-40 | 期权排除：目录夹具注入 `IO`/`HO` | `UNKNOWN` + `OPTION_EXCLUDED`；不得按 `IF`/`IH` 门槛归组；不进入默认集合 | pytest |
| W-B7-41 | 真实快照审计（SQL） | 每行 `gate_source_url`/`gate_effective_date`/`gate_last_verified` 与映射表逐行一致；同一 `trade_date` 的 `gate_map_version` 唯一且等于 `liquidity_meta.gate_map_version`；`BC` 无行 | SQL 结果 + 映射导出 diff |

### 9.2 默认策略副本（R-22）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B7-13 | admin 通过 `POST /api/users` 创建新用户，用新用户登录打开 `/strategies` | 列表出现恰好 1 条默认副本：`owner=本人`、`type=USER`、`source_template_key=DEFAULT_TREND_ATR`、可打开详情 | API JSON + 页面截图 |
| W-B7-14 | bootstrap 首个管理员（空库） | 管理员登录后同样有默认副本；`web_users.default_strategy_seeded_at` 非空 | SQL + API |
| W-B7-15 | 重复调用 seed 服务（测试内直接调用两次） | 不新增策略/版本；返回同一 strategy_id | pytest + SQL 计数 |
| W-B7-16 | seed 失败注入（模板加载抛错） | 用户创建 5xx；`web_users`/`strategies` 均无新行 | pytest + SQL |
| W-B7-17 | 副本编辑保存新版本 | 版本 +1，策略可读；当前版本更新 | API + 页面 |
| W-B7-18 | 副本作为回测输入 | `/api/backtest/jobs` 带该 strategy_id/version 返回 202 并最终 SUCCEEDED | API + 报告 |
| W-B7-19 | 副本创建实例并启动（SIM/有激活账号） | 实例创建成功并进入 STARTING/RUNNING（受现有权限/配额） | API + 页面 |
| W-B7-20 | 删除副本（无实例、无回测引用）→ 刷新/重新登录 | 列表无该策略；`default_strategy_seeded_at` 不变；不重建 | 页面 + SQL |
| W-B7-21 | 删除副本（有回测引用） | 按 §10 风险 1 裁决：若放宽则删除成功且历史回测仍可读；若保留则 409 并记录 BLOCKED | 裁决后补 |
| W-B7-22 | 已有用户迁移 | 升级后每个现存用户恰有 1 条 `DEFAULT_TREND_ATR` 副本；重复 upgrade 不新增；downgrade 后表/列删除且用户策略不丢 | `bash scripts/agent/test.sh mig` + SQL |
| W-B7-23 | E2E seed 账号 | 脚本创建的用户也有副本（回测默认依赖） | 脚本执行 + API |

### 9.3 新建策略双入口（R-24）

| 编号 | 操作路径 | 判定 | 证据 |
|---|---|---|---|
| W-B7-24 | `GET /api/strategies/templates` | 返回 enabled 模板；无 `code` 字段；未登录 401 | curl + pytest |
| W-B7-25 | 常用策略创建：选模板 → 只填表单 → 提交 | 200/201；策略详情 `source_template_key` 正确；v1 的 code/schema 等于模板；参数为表单值 | API JSON + 页面截图 |
| W-B7-26 | 常用策略弹窗 DOM | 无代码编辑器、无 JSON textarea、无「schema」字样输入框；品种为树选择 | 真实浏览器 DOM 断言 |
| W-B7-27 | 自定义策略创建：CodeMirror 输入代码 + 参数定义行 + 品种树 → 提交 | 200/201；schema 每字段有 label；参数值取自表单；无 JSON 文本输入 | API JSON + 截图 |
| W-B7-28 | 自定义策略缺 label | 422 `PARAM_SCHEMA_LABEL_REQUIRED`；弹窗保留；不写策略 | pytest + 页面 |
| W-B7-29 | `template_key` 与 `code` 同传；非法/禁用模板 | 422 `TEMPLATE_CODE_CONFLICT` / `TEMPLATE_NOT_FOUND` / `TEMPLATE_DISABLED`；无副作用 | pytest |
| W-B7-30 | 参数值表单标签（新建后回测弹窗） | 显示中文 label；DOM 不含 `fast_window` 等 key；`risk` 不渲染 | 真实浏览器断言 + 截图 |
| W-B7-31 | 同模板副本已存在再创建 | 409 `TEMPLATE_INSTANCE_EXISTS`；提示已有该模板策略 | pytest + 页面 |
| W-B7-32 | 回测新建策略下拉 | 默认选中默认副本；无「内置趋势策略（TREND_ATR）」选项；无策略时提示创建并禁用提交 | 页面断言 + `backtest.spec.ts` 更新后通过 |
| W-B7-33 | 旧创建契约回归 | 直接 `code+params_schema+params` 创建仍 200；历史策略列表/详情/回测不受影响 | pytest + API |
| W-B7-34 | 门禁 | 受影响 pytest + R1 + R0 一次、MIG、`npx vue-tsc -b`、Vitest、指定 E2E 全绿；无 warnings | 命令输出/退出码 |

## 10. 风险与冲突点（需主 agent/用户裁决）

1. **R-22 删除与回测引用冲突（阻塞 W-B7-21/W-B7-20 的完整链路）**：`delete_strategy` 目前对
   `BacktestRun.strategy_id` 有引用即 409 `STRATEGY_IN_BACKTEST`，而 R-22 验收要求「回测 → 删除 → 刷新仍为空」。
   `backtest_runs.strategy_id` 是文本快照、无 FK，报告已存 `report` JSONB，删除策略不会丢历史报告。
   **推荐**：放宽为「实例仍阻塞，回测引用不阻塞」（删除后历史回测显示策略已删除）；需产品确认，
   因为这改变了现有「被回测引用拒绝删除」的行为。
2. **门槛口径已裁决，但映射维护成本是长期风险**：2026-11-15 用户裁决为「交易所适当性硬编码映射」，
   CTP/TQ/TDX 均不提供适当性分类，无官方 API，因此映射只能人工维护。交易所规则会变（例：郑商所
   2026-05-07 新办法替代 2019 版；镍 2026-03、碳酸锂 2026-06 新纳入特定品种），映射条目必须有
   `source_url/effective_date/last_verified` 并纳入维护清单；`last_verified` 过期按 fail-closed 置
   `UNKNOWN`（L17），可能导致默认集合阶段性为空。需确认维护责任人与复核周期（见 §11）。
   该风险不影响 API/前端契约：换映射只改常量表与快照，不改接口。
3. **评分数据源 D-01 未冻结**：工程默认 `avg_turnover_20d`（与旧 `LIQUIDITY_BASIS` 同源，无多因子权重），
   快照 `score_source` 留痕；后续替换 provider 不改表结构与 API。**不猜 final list、不猜权重**。
4. **admin/bootstrap 是否 seed**：本设计推荐「全部新建用户（含 admin/bootstrap）seed」，否则回测默认策略
   无副本、且「不暴露内置入口」后 admin 无策略可选。若仅普通用户 seed，需另定 admin 回测默认入口。
5. **自定义策略参数定义是否显示技术 key**：参数值表单绝不显示 key；但自定义模式需要用户知道代码里使用的变量名。
   本设计允许「参数定义」行展示变量名（非 JSON、非参数值表单）；若要求连定义行也不显示 key，需要另定
   代码内声明 schema 的方案（可执行代码/静态解析），风险更高。
6. **快照过期默认空**：严格 fail-closed 会让用户在数据管道故障时打开回测弹窗无默认品种；本设计选择
   「空默认 + 明确提示 + 可手动选择」，不用旧评分静默默认。需确认可接受。
7. **移除内置策略入口会影响现有 E2E**：`backtest.spec.ts:97` 断言「内置趋势策略（TREND_ATR）」可见；
   B7b 必须同步改为默认副本断言，否则出现假红。`backtest_scan_permission.spec.ts` 使用历史内置任务，
   不受影响（扫描仍走内核）。
8. **映射与目录漂移**：`NO_GATE` 按用户口径是「其余普通商品」兜底，因此新上市品种会**自动进入
   散户组并可能进入默认集合**，在复核前存在「未核准品种被默认勾选」的风险。本设计用
   `unreviewed_symbols` + `status=PARTIAL` + 维护日志暴露，但不阻断（遵循用户口径）。
   当前目录含 `sc`（映射写 `SC`，已按大小写规范化处理）、不含 `BC`（映射保留，目录出现即生效）。
   若要求「未复核即 UNKNOWN」，属于加严口径，需用户重新裁决（见 §11-10）。
9. **映射 ≠ 交易权限**：映射表达「交易所对个人客户适当性资金门槛的分类」，不校验账户实际权限、
   不校验期货公司加收标准、不保证柜台可交易；分组只影响展示与默认勾选，手动仍可选任意品种
   （与 R-20/R-21 非目标一致）。若未来需要按账户真实权限过滤，属新需求，不在本设计。
10. **工作区已有未提交 WIP 实现，与设计契约存在差异（需裁决，不可两边并存）**：当前工作区存在
    `backend/src/futures_trading/common/instrument_eligibility.py` 与 `market.py` 的未提交改动，
    已实现「GATE 两组 + NO_GATE 兜底 + 散户排名 + `NO_GATE→RETAIL`」，与本次口径一致；但：
    - `source_url` 为交易所**根域名**（如 `http://www.cffex.com.cn/`），非具体规则页；`effective_date`/
      `last_verified` 统一为 2026-11-15（系统口径日），非规则实施日/品种纳入日（§2.1.1 要求后者）；
    - 无 `gate_map_version`、无快照表/`instrument_liquidity_runs`、无来源过期（L17）与来源非法
      （L02/L16）校验；
    - `legacy_tier` 由新评级映射（GATE→`TIER_*`，NO_GATE→评级），不是「旧成交额六档语义不变」（与 L10 冲突）；
    - `liquidity_meta` 无 `as_of/stale/stale_reason`，只有 `mapping` 数组。
    本设计页按完整契约保留，未改动 WIP 代码；B7a 需裁决「补实现对齐设计」还是「下调设计契约」，
    尤其是 L10（旧字段语义）与快照/新鲜度是否为本轮必需。

## 11. 待确认问题

1. ~~「10 万/50 万门槛」是否按「一手保证金」判定？~~ **已裁决（2026-11-15）**：不按保证金公式，
   改为交易所适当性硬编码映射；`GATE_500K` / `GATE_100K` / `NO_GATE` / `UNKNOWN` 集合见 §2.1.1。
   与其相关的遗留问题见本节 9–13。
2. 散户评分是否接受工程默认 `avg_turnover_20d`，还是必须等 D-01 的外部评分源（若是，B7a 可先落表与排名
   机制，生产快照全 `NO_SCORE` → 默认空，但 R-21 无法真实验收默认集合）？
3. admin/bootstrap/E2E 测试账号是否也 seed 默认副本（本设计推荐是）？
4. R-22 删除副本是否允许在存在回测记录时删除（推荐放宽）？还是要求先删除回测记录（当前无删除回测 API）？
5. 用户主动用常用策略再次创建同模板，是否允许（本设计推荐 409 提示已有）？还是允许第二份（则唯一索引需放宽为
   仅 seed 幂等）？
6. 自定义策略「参数定义」是否允许展示变量名 key（本设计允许）？
7. 快照过期/缺失时默认空、需手动选择，是否接受？
8. 默认副本名称/参数/模板代码内容（D-03）由谁定稿？本设计只给模板元数据契约与建议参数
   `fast_window/slow_window/atr_window/stop_multiplier`，不写死代码内容。
9. **映射维护责任与时效**：`last_verified` 复核阈值默认 365 天、过期即 `UNKNOWN`（L17）是否接受？
   维护责任人是谁（backend/ops/product）？建议每次交易所规则变更/新品种纳入特定品种后 5 个交易日内更新。
10. **NO_GATE 形态**：本设计按用户口径采用「其余普通商品兜底」——已注册且未命中 GATE 两组的品种
    自动落 `NO_GATE`，并计入 `unreviewed_symbols`/`PARTIAL` 告警。是否接受「新上市品种在人工复核前
    即进入散户组、可能被默认勾选」的风险？若要加严为「未复核即 `UNKNOWN`」，需另定新增品种发现
    机制与维护 SLA（当前 WIP 实现为兜底口径）。
11. **`BC` 目录缺失**：映射已保留 `BC`（GATE_100K），但当前 `instrument_catalog.json` 无该 symbol；
    是否补入目录（需确认行情源/合约可用）？不补时验收只要求「无快照行且不算缺失」。
12. **来源域名白名单**：`source_url` 是否硬校验仅允许交易所官方域名
    （`cffex.com.cn` / `ine.cn` / `shfe.com.cn` / `dce.com.cn` / `czce.com.cn` / `gfex.com.cn`）？
    交易所公告附件 PDF（如郑商所 2026 办法）是否允许作为 `source_url`？
13. **期权排除**：本轮只处理期货品种，若目录出现期权一律 `UNKNOWN/OPTION_EXCLUDED`；
    期权按标的期货门槛推断是否永久禁止（本设计建议永久禁止，另立需求）？

## 12. 非目标

- 不猜散户 final list、不猜评分权重/多因子、不承诺排名等价于收益。
- **不推导一手保证金、不按成交额/保证金率/账户资金反推门槛组**；门槛只来自显式适当性映射。
- **不接入适当性分类官方 API（不存在）、不在运行时抓取交易所网页**；映射为人工维护常量 + 来源留痕。
- **不做期权分组**（本轮期货专属）；期权按标的期货推断门槛属永久非目标。
- **不校验账户真实交易权限/期货公司加收标准**；映射 ≠ 柜台可交易，最终权限以柜台/交易所为准。
- 不改回测/交易风控；门槛与评级只影响展示与默认，不禁止手动选择，不授予/限制交易权限。
- 不删除旧 `liquidity_tier` 字段（兼容期保留；删除另立批次）。
- 不做模板的可视化编辑/DB 管理后台；模板注册表为常量。
- 不做用户自助注册（沿用 admin 创建/bootstrap）。
- 不做策略多文件/依赖管理；不做 R-23 多周期多规则配置。
- 不改回测/实例契约；不改扫描内置内核（Q16 已冻结保留）。
- 不做 admin 跨 owner 策略操作的权限收紧（B3-C 范围）。
- 不做快照历史查询 API/图表；只保留最新快照读取与批次日志。

## 13. 命名与生命周期

- 本页：`docs/agents/b7-liquidity-and-strategy-design.md`（项目期执行文档）。
- 映射表：`backend/src/futures_trading/trading/application/instrument_gate_map.py`（常量 + 来源）；
  校验脚本：`scripts/data/verify_gate_map.py`；映射版本号 `gate_map_version`（日期+序号）。
- 验收编号 `W-B7-xx`（35–41 为适当性映射专项）；批次 `B7a/B7b`；新增测试文件同步进
  `scripts/agent/regression-r1a.txt`/`r1b.txt`/`regression-mig.txt`。
- 闭环后由 product 沉淀永久教训到 `docs/agents/backend.md` / `frontend.md` / `product.md`，
  删除本页；历史由 git 保留。
