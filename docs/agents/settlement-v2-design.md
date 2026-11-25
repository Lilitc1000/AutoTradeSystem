# 结算单第二批：原始文本留存与结构化展示/CSV 导出设计页

> 状态：设计草案，待主控/用户确认后派发实现。
> 范围：正式结算单原始文本留存、板块结构化、详情 API、单文件 CSV 导出、前端展示与降级。
> 事实基线：2026-11-24 代码与运行行为（`backend/src/futures_trading`、`frontend/src`）。
> 用户已确认口径：保存正式结算单原文但不返回前端/不展示；前端只看结构化内容；导出只导一个
> CSV（不导 TXT，Excel/PDF 暂不做）；同账号同日有正式单时前端不显示自动快照（第一批后端已隐藏，
> 快照数据保留）；快照时间已改 15:30；正式单拉取/定时任务属第三批，本设计只留接口边界。

## 1. 背景与目标（一句话）

把“结算单只有对账摘要”升级为“原文可审计留存 + 板块可读展示 + 单文件 CSV 导出”，
同时保证原文不出后端、旧记录不伪造、R-17 既有行为不回退。

## 2. 现状事实（代码证据）

| 环节 | 现状 | 证据 |
|---|---|---|
| 模型 | `settlements` 仅 `account_id/date/source/diff_summary/settlement_positions/imported_at`，无原文、无板块 | `trading/infrastructure/persistence/models.py:805` |
| CTP 解析 | 只解析日期/客户权益/现金几项/持仓；成交、平仓、出入金、汇总未解析 | `trading/application/settlement.py:371` |
| 导入 | JSON / CTP 文本 / CSV / 自动识别四通道；同 `(account_id,date,source)` 覆盖 | `trading/router/trading.py:1965/2001/2035/2230`、`settlement.py:238` |
| 列表 | 已支持日期、分页、`total`；已隐藏“同账号同日有正式单”的 `ctp:<id>` 快照 | `trading/router/trading.py:2098` |
| 快照时间 | 代码已为北京时间 15:30 后 | `settlement.py:445`（`docs/features/settlements.md` 仍写 15:05，属文档滞后） |
| 前端详情 | 仅展示 `diff_summary`（权益/持仓数/差异/资金/差异行），无板块、无导出；选中行直接用列表数据 | `frontend/src/views/SettlementsView.vue:898-940`、`:859` |
| 序列化风险 | `_row_to_dict` 会把行对象**所有列**原样转 JSON；新增敏感列到 `settlements` 会直接泄露到列表 | `trading/router/trading.py:117` |

**关键缺口**：原文无处存；板块无处存；详情无独立接口；导出不存在。

## 3. 不变量（INV-S2）

逐条可检验；实现与 reviewer 按编号核对。

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-S2-01 | 原文只存于独立表 `settlement_documents.raw_text`；任何 API 响应、CSV、日志、audit、异常文案都不得包含原文内容或 `raw_text` 字段。 | 列表/详情/导出响应字节不含 fixture 原文特征串；grep 日志/audit。 |
| INV-S2-02 | 带原文的正式单通道（CTP 文本/CSV）导入时，结算行与原文 document 必须同一 DB 事务；任一失败全回滚，不存在“有原文却未留存”。JSON 归一化通道无原文，按 `raw_missing` 显式标记。 | 注入 document 写失败：`settlements` 无新行、API 5xx；JSON 导入 document 行 `raw_text IS NULL`。 |
| INV-S2-03 | 旧行、CSV/JSON 归一化通道、自动快照不伪造原文：无 document 行或 `raw_text IS NULL` 时明确标 `legacy_missing/raw_missing/snapshot_only`，不生成占位文本。 | 旧行详情 200 + 状态字段；`settlement_documents` 无该行。 |
| INV-S2-04 | 新导入的 `sections.positions` 与 `settlement_positions` 同源、同事务；对账仍只读 `settlement_positions`，`sections` 不反写 `diff_summary`。旧行仅允许“派生展示”且必须标注来源。 | 同一导入后两者持仓逐项相等；改 sections 不影响 diff 测试。 |
| INV-S2-05 | 板块三态必须可区分：`parsed`（成功，`rows=[]` 表示原文明确 0 条）、`unparsed`（原文有此板块但未能解析，必须有 `reason`，不写空 rows）、`absent`（原文无此板块）。禁止用空 rows 冒充“解析失败”。 | 构造缺表头/坏数字/无板块三类 fixture，断言三态。 |
| INV-S2-06 | 解析失败不得让整单静默降级：资金/持仓可解析时按现状导入并标 `partial`；整体无资金且无持仓时沿用 422，且不落结算行、不落原文。 | 两类 fixture：partial 落库；不可识别 422 且两表均无行。 |
| INV-S2-07 | 重复导入幂等：同 `(account_id,date,source)` 覆盖结算行与 document 行，不产生第二行；`raw_sha256` 相同可复用已解析 sections；唯一冲突不得 500。 | 连续导入两次：两表各 1 行；sha 相同不重解析（版本计数/单测）。 |
| INV-S2-08 | 不回退第一批与 R-17：列表过滤/排序/分页/聚合/快照隐藏不变；快照仍 15:30；R-17.1～17.6 行为不变。 | 既有 `test_trading_router.py`、`settlements_view.spec.ts` 回归全绿。 |
| INV-S2-09 | 详情/导出按单条资源鉴权：普通用户仅本人 owner 账号；admin 可全部；不可见统一 404（不区分不存在/越权）；`account_id IS NULL` 历史行仅 admin 可见。 | 四角色矩阵：本人 200、他人 404、admin 200、NULL 行普通用户 404。 |
| INV-S2-10 | 同账号同日已有正式单时，该 `ctp:<id>` 快照的详情/导出也返回 404，与列表一致，不能绕过列表直接按 id 访问。 | 构造同日正式单+快照：列表不返回；`GET` 两者快照 id 均 404。 |
| INV-S2-11 | CSV 单文件、单长表、固定列序、中文表头、UTF-8 BOM；`section` 取固定中文枚举；不导出 TXT、不导出原文、不导出 PII。 | 下载文件首字节 `EF BB BF`；表头逐字比对；内容无原文/PII 特征串。 |
| INV-S2-12 | CSV 注入防护：文本单元格（合约/项目/备注）若以 `= + - @ TAB CR` 开头，前置 `'`；数值列按数值格式化不受影响；所有文本按 RFC4180 双引号转义。 | fixture 合约 `=cmd`、备注 `@x`：单元格被中和；负数金额仍为 `-123.45`。 |
| INV-S2-13 | 导出 fail-closed：无可导出内容时 422 `SETTLEMENT_EXPORT_EMPTY`，不返回只有表头的文件；构建失败返回 5xx，不返回半截文件。 | 旧空行导出 422；注入 ODBC 异常 500 且响应体无 CSV。 |
| INV-S2-14 | 格式固定：金额 2 位小数、数量去尾零、日期 `YYYY-MM-DD`、空值为空字符串；CSV 不出现 `--`/`null`/`NaN`；方向/开平用固定中文枚举。 | 逐列断言 fixture 输出。 |
| INV-S2-15 | PII 最小化：sections 与 CSV 不包含客户号、身份证、银行账号、姓名、出入金流水号；只保留交易/资金字段。 | 原文含客户号 fixture：响应与 CSV 均不含该串。 |
| INV-S2-16 | 前端不展示原文、不提供查看/下载原文入口；旧行/partial 必须显式提示，不显示空表冒充成功。 | 详情页无“原文”按钮；旧行/partial 文案断言。 |
| INV-S2-17 | 时区沿用现状：导入入口（表单/JSON/CSV/CTP/快照）统一把业务日规范为 `Asia/Shanghai` 自然日 00:00 的 aware 时间再转 UTC 落库；列表过滤按 `_cst_date_start`，同日判定按 `date(timezone('Asia/Shanghai', date))` 比较（兼容历史 UTC 00:00 行），展示/导出日期按 Asia/Shanghai；禁止自行 `+8`。 | 跨日边界 fixture：表单 naive 与同日快照落成同一 CST 自然日、UTC 不偏移；历史 UTC 00:00 行与同日新行仍只存在一行。 |
| INV-S2-18 | 迁移安全：新表为 additive、旧行不回填；`downgrade` 时若存在任何 `raw_text` 非空或 `sections` 非空则 fail-closed 拒绝，避免静默丢唯一原始件。 | MIG 测试：有数据 downgrade 非零；清空后可降。 |
| INV-S2-19 | 解析资源上限：原文 > 2 MiB 或 > 20000 行时 422 `SETTLEMENT_TOO_LARGE`，不落库、不落原文。 | 超限 fixture：两表均无行。 |
| INV-S2-20 | 原文留存与结算记录同生命周期；账号删除使 `account_id` 置 NULL 时原文随记录保留，不自动删除、不提供删除 API；仅 backend/DB 可访问。 | 删除账号后 document 仍在；无删除端点。 |

## 4. 数据模型

### 4.1 结论

- **新增独立表 `settlement_documents`（一对一）**，不在 `settlements` 加列。
  理由：① `_row_to_dict` 泛序列化会把新增列直接带进列表，原文必泄露（INV-S2-01）；
  ② 列表不读大字段，避免每页 50 行拖原文；③ 旧行“无 document 行”天然表达 `legacy_missing`。
- **sections 存 `JSONB`**（同一 document 行），按版本化 schema 存归一化板块；
  不做“按需解析”：解析器版本会漂移，历史展示必须可复现，原文可重解析但不自动重解析。
- **需要 migration**：只 `create table` + 索引，不改既有列；不 seed、不回填。

### 4.2 DDL 草案（不是 migration）

```sql
CREATE TABLE settlement_documents (
    id BIGSERIAL PRIMARY KEY,
    settlement_id BIGINT NOT NULL UNIQUE
        REFERENCES settlements(id) ON DELETE CASCADE,
    raw_format VARCHAR(16),                -- ctp_text | csv | NULL
    raw_text TEXT,                         -- 原文；仅 DB，不进任何响应
    raw_sha256 CHAR(64),
    raw_bytes INTEGER,
    sections JSONB,                        -- 归一化板块；NULL=无结构化
    sections_version SMALLINT NOT NULL DEFAULT 1,
    parse_status VARCHAR(16) NOT NULL,     -- parsed | partial | raw_missing | snapshot_only
    parse_warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    parsed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_settlement_documents_status CHECK (
        parse_status IN ('parsed','partial','raw_missing','snapshot_only')
    )
);
CREATE INDEX ix_settlement_documents_sha ON settlement_documents (raw_sha256)
    WHERE raw_sha256 IS NOT NULL;
```

- `settlement_id` 唯一：一条结算记录最多一份原文/结构化快照。
- `ON DELETE CASCADE`：只有显式删除结算行才删原文；账号删除是 `SET NULL`，不触发。
- `raw_format` 仅在 `raw_text` 非空时写 `ctp_text`/`csv`；JSON 归一化导入不存原文，
  `raw_format=NULL`、`parse_status='raw_missing'`。
- `parse_status` 不含 `legacy_missing`：旧行没有 document 行，由详情接口推导为
  `legacy_missing`（避免迁移回填大表）。
- `downgrade`：若存在 `raw_text IS NOT NULL OR sections IS NOT NULL` 的行则抛错拒绝，
  与 `roll_plans` 的降级纪律一致（INV-S2-18）。

### 4.3 sections schema（固定，`sections_version=1`）

```json
{
  "version": 1,
  "funds": {"status": "parsed", "reason": null,
            "items": [{"key": "balance", "label": "期末结存", "value": "1000000.00"}]},
  "cash_flows": {"status": "absent", "reason": null, "rows": null},
  "trades": {"status": "parsed", "reason": null,
             "rows": [{"date": "2026-10-21", "contract": "rb2701",
                       "direction": "LONG", "offset": "OPEN",
                       "quantity": "2", "price": "3044",
                       "amount": "608800.00", "fee": "12.00", "close_pnl": null}]},
  "closes": {"status": "absent", "reason": null, "rows": null},
  "positions": {"status": "parsed", "reason": null,
                "rows": [{"contract": "rb2701", "direction": "LONG",
                          "quantity": "2", "avg_price": "3044",
                          "settle_price": "3050", "margin": "6090.00",
                          "position_pnl": "120.00"}]},
  "position_summary": {"status": "absent", "reason": null, "rows": null},
  "delivery": {"status": "absent", "reason": null, "rows": null}
}
```

- 枚举：`direction` = `LONG/SHORT/UNKNOWN`，`offset` = `OPEN/CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY/UNKNOWN`；
  展示/CSV 再映射中文，**未知值不猜**。
- 金额/数量/价格一律存字符串保精度（与项目 Decimal→str 口径一致）。
- `status='unparsed'` 时 `rows` 必须缺省或 `null`，`reason` 取有限枚举：
  `section_not_found`（不会与 absent 同时出现）、`header_unrecognized`、`row_invalid`、
  `text_truncated`。`absent` 表示原文确实没有该板块。
- 不存客户号/姓名/银行账号/出入金流水号等 PII；`funds` 只保留能映射到规范 key 的
  资金项（未知自由文本 label 不落库，避免 `Client ID: 123456` 一类英文 PII 旁路，INV-S2-15）。

### 4.4 与既有列的关系

- `settlement_positions` **保留**为对账与旧行兼容的权威留档；`sections.positions` 仅供展示。
- 新导入必须同事务写两处；对账、`diff_summary`、权益曲线仍走现有路径，零改动。
- 旧行无 document 但有 `settlement_positions`：详情可“派生展示持仓”，必须标
  `derived_from=settlement_positions`，且其它板块标 `legacy_missing`，不伪造。
- CSV 多组导入（同一文本按 date+source 拆多行）时，每个 settlement 行各写一份 document：
  `raw_text` 相同（sha 相同）、`sections` 为该行所属组；不为“节省存储”让部分行缺原文。

## 5. 解析边界

### 5.1 支持的板块（固定枚举）

| section | 来源标题（中/英） | 行类型 | 固定字段 |
|---|---|---|---|
| `funds` | 资金状况 / Account Summary | 键值 | `item(label/value)` + 规范 key |
| `cash_flows` | 出入金明细 / Deposit & Withdrawal | 表 | 日期、类型、金额（备注不提取） |
| `trades` | 成交明细 / Trade Detail | 表 | 日期、合约、方向、开平、数量、价格、成交额、手续费、平仓盈亏 |
| `closes` | 平仓明细 / Close Detail | 表 | 日期、合约、方向、数量、开仓价、成交价、平仓盈亏 |
| `positions` | 持仓明细 / Position Detail | 表 | 合约、方向、数量、持仓均价、结算价、保证金、持仓盈亏 |
| `position_summary` | 持仓汇总 / Position Summary | 表 | 同持仓（若与明细重复，两者都保留，不合并猜算） |
| `delivery` | 交割明细 / Delivery | 表 | 日期、合约、方向、数量、价格、金额 |

- 板块定位：按已知标题关键词切段；表格按 `|` 分列，**按表头名映射字段，不依赖列序**；
  中英文表头别名集中维护（与现有 `_COLUMNS` 风格一致）。
- `funds` 规范 key（未知项不落库，避免自由文本 label/值泄露 PII）：`equity/balance/
  available/margin/commission/deposit_withdraw/close_pnl/position_pnl/risk_ratio`。
- 板块结束条件：下一个已知板块标题、文件尾、或连续空行。
- 未知板块（券商附加段）只记录标题与 `unparsed`，不解析、不展示原文。
- 明确不做：Excel、PDF、券商专有格式、OCR、跨行续行猜测、金额单位换算。

### 5.2 降级规则（fail-closed，禁止伪造）

- 标题存在但表头不识别 → `unparsed/header_unrecognized`。
- 表头识别但某行数字/日期非法 → 该行丢弃并标 `row_invalid`，板块仍 `parsed`；
  `parse_warnings` 记录行号与原因（不含原文）。
- 标题存在且“共 0 条/笔”或 `total 0 rows` → `parsed rows=[]`（真实空板块）；
  金额合计 `合计：0.00` / `Total: 0.00` 不算行数声明，无数据行时按 `text_truncated`。
- 标题不存在 → `absent`。
- 资金/持仓成功、其它板块失败 → 正常导入，`parse_status='partial'`。
- 整体无 equity 且无 positions → 沿用现有 422 `SETTLEMENT_FORMAT_UNRECOGNIZED` /
  `SETTLEMENT_PARSE_FAILED`，**不落结算行、不落原文**。

### 5.3 第三批边界（本设计不展开）

- 第三批定时/柜台拉取正式单时，只需调用
  `import_settlement(..., document=SettlementDocumentInput(raw_format="ctp_text", raw_text=..., sections=..., parse_status=...))`；
  本批把该入口与事务语义固化，第三批不新增存储路径。
- 拉取失败/空内容时的重试、调度、告警归第三批；本批不实现。

## 6. API

### 6.1 列表（不改行为）

`GET /api/trading/settlements` 保持现有参数、排序、分页、聚合、快照隐藏。
**不新增** `sections`/`raw` 字段；旧前端零改动。

### 6.2 详情（新增）

`GET /api/trading/settlements/{settlement_id}`

- 返回：结算行现有字段（`_row_to_dict` 白名单，不含任何原文）+
  `sections`（可为 null）、`sections_status`（`parsed|partial|raw_missing|snapshot_only|legacy_missing`）、
  `parse_warnings`、`exportable`（bool）、`source_kind`（`formal|snapshot`）。
- 权限：
  - 普通用户：行 `account_id ∈ 本人账号`；否则 404；`account_id IS NULL` → 404。
  - admin：任意；`account_id IS NULL` 历史行可看（与列表 aggregate 口径一致）。
  - 统一 404 错误体 `SETTLEMENT_NOT_FOUND`，不区分“不存在/无权”。
- 快照可见性：若行是 `ctp:%` 且同账号同日存在正式单 → 404 `SETTLEMENT_SNAPSHOT_SUPERSEDED`
  （INV-S2-10），与列表隐藏一致。
- **路由顺序**：`/{settlement_id}` 必须注册在 `/settlements/equity-curve` 之后，
  或路径参数用 int 转换器，防止遮蔽 `equity-curve`；加回归断言。
- 响应构造必须显式字段白名单，禁止 `SELECT *` 后整行拼入（INV-S2-01）。

### 6.3 CSV 导出（新增）

`GET /api/trading/settlements/{settlement_id}/export.csv`

- 响应头：`Content-Type: text/csv; charset=utf-8`；
  `Content-Disposition: attachment; filename="settlement-{id}-{YYYYMMDD}.csv"`（ASCII 安全）；
  `X-Content-Type-Options: nosniff`。
- 内容：UTF-8 BOM + 单个长表（见 §7）；不返回原文、不打包、不导 TXT。
- 权限与可见性：与详情完全一致（同一鉴权函数；快照 superseded 404）。
- 空数据：无可导出 section 且无 `settlement_positions` → 422 `SETTLEMENT_EXPORT_EMPTY`。
- 审计：写 `settlement.export`（`settlement_id`、`rows`、`bytes`、`actor`；**不含内容**）。
- 构建顺序：先在内存拼完整 bytes，成功后一次响应；任何异常 5xx 且不写部分内容（INV-S2-13）。

### 6.4 错误码

| code | HTTP | 场景 |
|---|---|---|
| `SETTLEMENT_NOT_FOUND` | 404 | 不存在/无权/NULL 行普通用户 |
| `SETTLEMENT_SNAPSHOT_SUPERSEDED` | 404 | 快照被同日正式单取代 |
| `SETTLEMENT_EXPORT_EMPTY` | 422 | 无可导出板块/持仓 |
| `SETTLEMENT_TOO_LARGE` | 422 | 原文超上限（导入入口） |
| `SETTLEMENT_PARSE_FAILED` / `SETTLEMENT_FORMAT_UNRECOGNIZED` | 422 | 维持现状 |

## 7. CSV 格式（单文件长表）

### 7.1 结论

**单文件、单长表、17 列固定顺序**，用 `板块` 列区分 section。多段表头会破坏固定列且
Excel 难筛选；长表可直接排序/透视，最符合“可读、固定列、板块区分”。

### 7.2 列定义（固定中文表头，顺序不可变）

| # | 表头 | 适用 section | 格式 |
|---|---|---|---|
| 1 | 板块 | 全部 | 固定中文枚举（见 §7.3） |
| 2 | 序号 | 全部 | 该 section 内 1 起 |
| 3 | 日期 | 出入金/成交/平仓/交割 | `YYYY-MM-DD`；资金/持仓留空 |
| 4 | 合约 | 成交/平仓/持仓/汇总/交割 | 原文合约代码（文本防护） |
| 5 | 方向 | 成交/平仓/持仓/汇总/交割 | `买/卖/未知` |
| 6 | 开平 | 成交 | `开仓/平仓/平今/平昨/未知` |
| 7 | 数量 | 成交/平仓/持仓/汇总/交割 | 去尾零 |
| 8 | 价格 | 成交（成交价）/平仓（成交价）/交割 | 去尾零，不补零 |
| 9 | 开仓价 | 平仓/持仓（均价） | 去尾零 |
| 10 | 成交额 | 成交/交割 | 2 位小数 |
| 11 | 手续费 | 成交 | 2 位小数 |
| 12 | 平仓盈亏 | 成交/平仓 | 2 位小数 |
| 13 | 结算价 | 持仓/汇总 | 去尾零 |
| 14 | 保证金 | 持仓/汇总 | 2 位小数 |
| 15 | 项目 | 资金状况/出入金 | 资金项中文名/出入金类型 |
| 16 | 金额 | 资金状况/出入金/交割 | 2 位小数 |
| 17 | 备注 | 全部 | 仅结构化非敏感说明；空值为空 |

### 7.3 section 枚举与顺序

`资金状况` → `出入金` → `成交明细` → `平仓明细` → `持仓明细` → `持仓汇总` → `交割明细`。
内部 key 对应：`funds/cash_flows/trades/closes/positions/position_summary/delivery`。
空板块不产生行；全部为空 → 422（INV-S2-13）。

### 7.4 格式与安全

- 编码：UTF-8 BOM；行尾 `\r\n`；文本字段双引号包裹，RFC4180 转义（`"` → `""`）。
- 金额 2 位小数；数量/价格去尾零；负数用 `-`；空值空字符串；不输出 `--/null/NaN`。
- 注入防护：`合约/项目/备注` 等文本若以 `= + - @ \t \r` 开头，前置 `'`；
  数值列（7/8/9/10/11/12/13/14/16）按数值输出，不加前缀（负数合法）。
- 不导出原文、不导出客户号/银行账号/流水号；出入金“备注”不提取自由文本，避免 PII。

## 8. 前端

- 详情卡片保留现有摘要/对账/差异；下方新增板块区（`n-tabs` 或折叠），仅显示：
  - `parsed` 且有内容（资金 items 非空、或 rows 非空）的板块；
  - `unparsed` 以 warning 列出板块名 + 中文原因；
  - `absent` 不显示；
  - 旧行仅显示现有摘要 + 提示“历史记录仅保留对账摘要，无完整板块”；
  - 旧行有 `settlement_positions` 时显示“持仓明细（来自导入留档）”。
- 选中记录时按 id 拉详情；请求带 seq 防止快速切换竞态；详情失败时保留列表行摘要，
  显示“完整板块加载失败”+ 重试，不伪造空表。
- 导出按钮：详情头部 `导出 CSV`（`data-testid="settlement-export"`）；
  有查看权限即可导出（含 admin 查看他人只读场景）；无可导出内容时禁用并提示。
  下载走 fetch→blob，解析错误体；文件名 `settlement-<id>-<YYYYMMDD>.csv`。
- 不新增“查看原文/下载原文”入口（INV-S2-16）。
- 兼容旧后端：详情端点缺失（404）或响应缺 `sections_status` 时，隐藏板块与导出按钮，
  保留现有摘要，按 `legacy_missing` 提示（不把空响应当解析失败）。
- 表格展示：金额右对齐、等宽数字；长表限高滚动或分页；方向/开平用中文枚举。
- 列表不改结构、排序、分页、快照隐藏；不改权益 Tab。

## 9. 失败路径矩阵

| 场景 | 行为 | 可见结果 |
|---|---|---|
| 导入时原文解析失败（板块级） | 资金/持仓成功则照常导入，`partial`；否则 422 且不落库 | 详情 warning；CSV 只导成功板块 |
| 导入写 document 失败 | 整单事务回滚 | API 5xx；两表无新行 |
| 原文缺失（旧行/JSON/快照） | 不伪造；按状态降级 | 详情 `legacy_missing/raw_missing/snapshot_only` |
| 旧行无 document 有持仓留档 | 只派生展示持仓 | 标注“来自导入留档” |
| 无权限/他人账号/NULL 行普通用户 | 404，不泄露存在性 | 统一错误体 |
| 同账号同日快照被正式单取代 | 详情/导出 404 | 与列表一致 |
| 导出无内容 | 422 `SETTLEMENT_EXPORT_EMPTY` | 前端 toast/禁用 |
| 导出构建异常 | 5xx，不返回半截文件 | 前端错误提示 |
| 原文超限 | 422 `SETTLEMENT_TOO_LARGE`，不落库 | 导入弹窗错误 |
| 并发重复导入 | 唯一键覆盖/upsert，不 500 | 单行、幂等 |
| 详情请求失败 | 保留列表摘要 + 错误提示 | 不白屏、不伪造 |
| 快照无正式单 | 正常展示/导出已有资金/持仓 | 不出现成交/出入金板块 |

## 10. 影响面与改动顺序

**后端**
1. `models.py`：新增 `SettlementDocument`；`settlements` 不动。
2. 新迁移：`backend/migrations/versions/<rev>_settlement_documents.py`（additive + 降级 fail-closed）。
3. `application/settlement.py`：sections 解析（新模块可拆 `settlement_sections.py`）、
   `SettlementDocumentInput`、`import_settlement` 同事务写 document；快照/JSON 构造最小 sections。
4. `router/trading.py`：详情、CSV 导出、鉴权、错误码、审计；路由顺序防遮蔽 `equity-curve`。
5. 测试：`tests/application/test_settlement_sections.py`、`test_settlement_export.py`、
   `tests/processes/test_settlement_detail_router.py`、
   `tests/persistence/test_settlement_documents_migration.py`；同步 `regression-mig.txt` 与 R1 分组。

**前端**
1. `api/settlements.ts`：`detail`、`exportCsv` 类型与请求。
2. `views/SettlementsView.vue`：详情拉取、板块展示、降级、导出按钮。
3. `tests/settlements_view.spec.ts`：fetch mock 补详情/导出路径；
   新增 `tests/e2e/settlement_detail.spec.ts`（语义命名，符合 E2E 命名门禁）。

**顺序**：S2-A（存储+解析）→ S2-B（API/导出）→ S2-C（前端）→ S2-D（门禁/收口）。
后一批不得先改前一批契约。

## 11. 批次划分（每批可独立验收、可独立开会话）

### 11.1 批次矩阵

| 批次 | 范围 | 依赖 | 必须守住的不变量 | 交付物 |
|---|---|---|---|---|
| Wave S2-A | 新表/迁移、板块解析、import 同事务写 document、快照/JSON 最小 sections | 无 | INV-S2-01～08、17～20 | 迁移/模型/解析/导入 + 单测/MIG；WS2-01～07 |
| Wave S2-B | 详情 API、CSV 导出、鉴权/错误码/审计、路由顺序 | S2-A | INV-S2-09～15 | API/导出 + 测试；WS2-08～16 |
| Wave S2-C | 前端详情板块、降级、导出按钮、Vitest/E2E | S2-B | INV-S2-16、08 | 前端代码/测试/截图；WS2-17～20 |
| Wave S2-D | R1/R0/MIG/R2/E2E 门禁、reviewer/ui 收口、证据与文档回写 | A/B/C | 全部 | 门禁证据/结论；WS2-21～24 |

### 11.2 每批硬约束流程（统一）

1. 实现前 1 页设计（本页对应章节 + 本批不变量/影响面/失败路径）。
2. 只改本批范围；P1/P2 记录，不带入。
3. 受影响测试 + R1 + R0 一次（迭代期只跑 T0/T1a；冻结后 R1 一次，提交前 R0 一次）；
   迁移走 MIG。
4. reviewer 只审本批 diff；原文/PII/权限/迁移为高风险，**强制独立 review**；最多 2 轮修复。
5. 交付物：代码 + 测试 + 证据（命令/退出码/SQL/API JSON/截图）+ reviewer 结论 + 本批状态。

## 12. 验收标准（供 test 消费）

| 编号 | 层级 | 内容 | 判定/命令 |
|---|---|---|---|
| WS2-01 | MIG | 新表 upgrade/downgrade；有原文时 downgrade fail-closed | `bash scripts/agent/test.sh mig`（新增迁移测试） |
| WS2-02 | T0 | 七板块解析：资金/出入金/成交/平仓/持仓/汇总/交割 | `bash scripts/agent/test.sh pytest tests/application/test_settlement_sections.py -x` |
| WS2-03 | T0 | 三态：`parsed/unparsed/absent` 与 `reason`；空 rows 不冒充失败 | 同上，三类 fixture 断言 |
| WS2-04 | T0 | 数字/日期非法行丢弃但板块可解析；不写 0 伪造 | 同上 |
| WS2-05 | T0 | 同事务：document 写失败 → 结算行回滚、无原文 | `test_settlement_sections.py` 注入用例 |
| WS2-06 | T0 | 幂等：重复导入单行；sha 相同复用 sections | `test_settlement.py` 扩展 |
| WS2-07 | T0 | 快照/JSON 最小 sections 与状态 `snapshot_only/raw_missing` | `test_settlement.py` |
| WS2-08 | T1a | 旧行无 document：详情状态 `legacy_missing`；有持仓可派生 | `test_settlement_detail_router.py` |
| WS2-09 | T0 | 权限矩阵：本人 200、他人 404、admin 200、NULL 普通用户 404 | 同上，四角色 |
| WS2-10 | T0 | 快照 superseded：详情/导出 404，与列表一致 | 构造同日正式单+快照 |
| WS2-11 | T0 | 详情响应不含 `raw_text`/PII；仅白名单字段 | 响应字节 grep fixture 特征串 |
| WS2-12 | T0 | CSV：BOM、17 列中文表头、section 顺序、空值/金额/数量/日期格式 | `test_settlement_export.py` |
| WS2-13 | T0 | CSV 注入防护：`=cmd`/`@x`/负数金额 | 同上逐格断言 |
| WS2-14 | T0 | 空导出 422；构建异常不返回半截文件 | 同上 |
| WS2-15 | T0 | 导出审计 `settlement.export` 不含内容 | SQL/audit 断言 |
| WS2-16 | T0 | `GET /settlements/equity-curve` 未被详情路由遮蔽 | `test_settlement_equity_router.py` 回归 |
| WS2-17 | T1b | 既有列表/快照隐藏/分页/R-17 回归 | `bash scripts/agent/test.sh r1a`、`r1b` |
| WS2-18 | T0 | 前端板块渲染/旧行/partial/空/导出禁用 | `cd frontend && npx vitest run tests/settlements_view.spec.ts`；类型检查 `bash scripts/agent/test.sh r2` |
| WS2-19 | E2E | 管理员导入 fixture → 详情板块 → 下载 CSV（BOM/表头/行数） | `bash scripts/agent/test.sh e2e tests/e2e/settlement_detail.spec.ts` |
| WS2-20 | E2E | 普通用户他人账号详情/导出 404；快照 superseded 不可见 | 同上 |
| WS2-21 | T1b | R1 全量一次（含新增交易测试入组） | `bash scripts/agent/test.sh r1` |
| WS2-22 | T2 | R0 全量一次 | `bash scripts/agent/test.sh r0` |
| WS2-23 | T3 | 真实 CTP/券商结算单样例（外部不可得记 `BLOCKED(EXTERNAL)`，不判代码失败） | 真实样例导入 + 板块/导出人工核对 |
| WS2-24 | 门禁 | reviewer + ui 签收 + 证据落盘 + 文档回写 | 评审结论/截图/`result.md` |

## 13. 非目标

- 不做 TXT 导出、Excel、PDF、压缩包、多文件导出。
- 不做第三批定时拉取/柜台 `ReqQrySettlementInfo` 实现（只留 `import_settlement` 入口边界）。
- 不改 R-17 六项口径、不改第一批列表参数/排序/分页/聚合/快照隐藏规则。
- 不改快照 15:30 与快照数据保留策略。
- 不做历史行回填/重解析、不做原文前端查看/下载、不做板块编辑。
- 不做券商专有格式/OCR/跨行猜测；未知板块只标记不解析。
- 不改 `equity=Balance`、账号隔离、时区等既有架构决策。

## 14. 风险（最重要的 5 个）

1. **原文泄露**：`_row_to_dict` 泛序列化 + 新列会直接泄露。已用独立表规避；reviewer 必须检查
   详情/导出响应白名单与日志/audit 不含原文。
2. **真实版式差异**：CTP/券商结算单标题与表头版本多，合成 fixture 不能覆盖全部；无真实样例时
   WS2-23 只能 `BLOCKED(EXTERNAL)`。缓解：表头别名、未知板块不阻断、原文留存可重解析。
3. **路由遮蔽**：`/{settlement_id}` 若先注册会吞掉 `/settlements/equity-curve`；
   WS2-16 专门回归。
4. **权限与快照绕过**：详情/导出若只按 id 查而不套列表可见性，可绕过快照隐藏或跨账号；
   INV-S2-09/10 强制矩阵测试。
5. **前端竞态与 mock**：快速切换记录、详情失败、现有 E2E `page.route` catch-all 未覆盖新路径，
   可能导致旧用例误判；需 seq 防竞态并同步 mock/用例。

## 15. 待确认问题（附推荐默认）

1. 快照记录是否允许导出？**默认允许**：无正式单时用户能看到快照，导出仅其已有资金/持仓，
   不伪造其它板块。
2. admin 查看他人（只读）是否允许导出？**默认允许**：导出是读操作，与详情同权限。
3. 账号删除后原文是否清理？**默认保留**（随结算记录），不提供删除 API；如需清理由 DBA 脚本，另立需求。
4. JSON 归一化导入是否保存请求 JSON 作为原文？**默认不保存**（`raw_missing`），
   仅 CTP 文本/CSV 文件保存原文，避免把归一化数据伪装成柜台原文。
5. 真实结算单样例缺失时的验收口径？**默认**：合成 fixture 验代码，真实样例 `BLOCKED(EXTERNAL)`，
   不判代码失败。

## 16. 设计页生命周期

本页为项目期执行文档：实现签收后由 product 沉淀永久口径（结算单原文留存/板块 schema/CSV 列契约）
到 `docs/agents/backend.md`、`frontend.md` 或 `docs/features/settlements.md`，然后删除本页；
git 历史保留。删除前需确认 WS2-01～24 均有结论（PASS/BLOCKED/EXEMPT）。
