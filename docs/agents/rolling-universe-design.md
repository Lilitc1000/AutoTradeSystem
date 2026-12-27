# Rolling Universe（自动跟踪品种范围）设计页

> 状态：已评审实现 + 复审通过（reviewer P0=0/P1=0，原 P2-1..P2-5 关闭；P2-A/P2-B 已收口，见 `docs/backlog.md` Q-09），实际迁移 `f0a1b2c3d4e5`，UI 签收通过（2026-12-26）；项目期设计页保留。范围：daily after-close 评估、下一交易日起生效、IR/CODE、回测、实盘、前端与迁移。**不改任何既有 plan hash、静态报告与交易退出语义。** 用户可见术语以 `docs/agents/rolling-universe-ui-plan.md` 为准（“自动跟踪 / 准入分组 / 参考名单 / 当前生效名单 / 仅平仓”）；本文的 `RETAIL`、`auto_turnover`、`snapshot` 等仅是内部契约。

> 2026-12-26 模板特性决策：前端新建向导不暴露模板选择/模板 auto 入口；「常用策略来源」仅三种预设；模板 API/`template_key`/`source_template_key`/同模板单副本 409 已彻底移除，仅保留内部新用户默认 seed（普通 CODE 策略，无默认 tag/来源标记）；见 `docs/agents/rolling-universe-ui-plan.md` 文首注记。

> 2026-12-27 换月口径纠正：canonical `roll_events_validated.json` 历史 2022-12-05～2025-12-31 恢复为 TDX 推断（TDX raw + TQ 日线指纹；default40 `tdx_l8_inferred` 674 + 其它历史 `tq_daily` 1479），仅 2026-12-10 起用 TQ mainmap（53）；2026 前段 TDX L8 指纹（439）；共 2021 条/86 品种（2026-12-27 最新：窗口前 TDX daily-only 预热 164 + 窗口内 TDX 1259 + legacy 106 + 2026 前段 439 + 近期 53；窗口前仅保留最近 120 根 TDX L8/L9 日线）。旧 mainmap 全历史 1798 条作废。实盘新增首段前 preopen 检测（主路径）、16:30 normal 兜底；回测按事件交易日首根，实盘/回测是否同刻待真实 T3。详见 Q-10/Q-11。

## 0. 目标与对 PRD 的技术修正

目标：按冻结在策略版本中的规则，每日收盘后对当前注册品种做严格窗口评估，生成不可变成员快照；次日首段起纳入/移出，移出只禁新开仓，清仓且无未终态单后释放订阅；全链路可审计、可恢复、无默认名单回退。

必须修正的 PRD 点：

1. **现有 `_avg_turnover_20d` 不能直接当 resolver**：`router/market.py:214` 是 `sort_values("ts").tail(20)`，不按交易日历、不校验连续/重复/as-of、只用于市场页展示与静态默认勾选。保留其展示口径；新 resolver 单独实现，二者只共享纯数学（乘数/金额），不得互调。
2. **`RETAIL` 不是“账户可交易”**：`common/instrument_eligibility.py` 中 `RETAIL` 对外映射 `NO_GATE`（无交易所适当性门槛），`GATE_100K/GATE_500K` 是交易所门槛组；本功能不校验账户验资/权限。`HIGH/MEDIUM/LOW` 散户评级、`default_selected` 和 `default40` 只属于静态选择（且是 2026 当前快照，用于历史有偏），**绝不作为 auto 的候选/回退，也不作历史基准**。
3. **历史不存在 PIT 资格/注册表**：资格映射生效日为 2026-11-15，合约乘数来自当前内核/目录，`known_symbols()` 是当前注册表。用当前这三者回测历史会带幸存者/资格/乘数偏差；2024-11-08 与 PIT40 对齐是研究数据核对，不是产品保证。要做严格 PIT 必须另建版本化资格表/注册表历史，超出 v1。
4. **快照只能在数据 final 之后生成**：`maintenance` 16:30 先 backfill/build，当前没有完成水位。本设计新增原子 marker；不能拿盘中/未 final 日线评估。周五夜盘属周一，生效边界是周五 21:00（见 §6）。
5. **完整候选并集不能一次性入内存**：当前回测把全量 `bars`/event list 装配进内存，4GiB 下 86 品种 1m 全年必炸。rolling 回测必须走流式 replay（§5），不是把 86 品种塞给旧 loader。
6. **写死 `INSTRUMENTS` 的 CODE 不会自动知道新成员**：新增只读 SDK 元数据/名单 API；旧 CODE 不加迁移魔法，自动跟踪需新版本代码配合；父进程门禁仍强制禁新开仓。
7. **2026 封存是验收/研究纪律，不是产品 422**：不改生产日期控件；验证性回测的 `end_date` 必须 ≤ 2025-12-31，live 当前数据/预览可用当前日期。若产品要硬门禁，需用户明确。

## 1. 不变量（每条可测）

| ID | 不变量 |
|---|---|
| INV-RU-01 | auto 与 symbols 两种 universe 严格互斥；auto 禁 `symbols`，static 禁 auto 字段；所有 auto 默认值在规范化时显式物化；未知字段/非法枚举/越界一律 422 且不落库。 |
| INV-RU-02 | 严格窗口：`as_of` 必须是交易日；窗口恰为 `as_of` 及之前 `N-1` 个交易日历交易日；每交易日恰有一根 final day bar；缺失、重复、非正 close、负 volume、非法乘数均给出符号级原因；禁止 `tail(N)` 兜底。 |
| INV-RU-03 | 评分只用窗口内原始 `close × volume × multiplier`；volume=0 是合法的 0 成交额；`total_turnover_yuan >= threshold_yuan × N` 为精确 Decimal 比较；`avg_turnover_yuan` 仅展示，不用于判定。 |
| INV-RU-04 | 成员 = 所选组、注册、非 NO_SOURCE、数据完整且达阈值的全部品种；无 top-N、无排名门槛、无最低人数；UNKNOWN 永不入选；合法零成员 = 至少一个候选完成完整窗口评分且全部低于阈值，`evaluated_count==0` 是全局数据失败而非零成员。快照/合格集合口径不变；生效名单的配额上限见 §10.1（用户 2026-12-26 决策）。 |
| INV-RU-05 | 单品种数据/元数据错误只排除该品种；全局错误（日历/数据根/资格目录不可用、所有候选读失败或无候选完成窗口=`evaluated_count==0`、持久化失败）保留上一份成员并阻断该实例全部新开仓；不回落任何默认池。 |
| INV-RU-06 | 同一 `(policy_hash, as_of_trading_day)` 至多一份快照；重复评估返回既有快照；有效日固定 `next_trading_day(as_of)`；快照一旦写入不可变，后到数据/补数不回写。 |
| INV-RU-07 | 只追加新版本；auto policy 写入 `strategy_versions.plan` 与实例 `plan_snapshot`；`plan_hash = sha256(canon_json(normalized_plan))`；static plan 的规范化、hash、静态回测/报告逐位不变；快照/应用 ID 不进入任何 plan hash。 |
| INV-RU-08 | 实时生效只在 `effective_trading_day` 的第一个交易时段（含夜盘，`trading_day_of(bar.ts) >= E`）；周五 21:00 首根即周一；下一日名单须在 `cutoff(E)=21:00 前 30 分钟` 前完成预置，cutoff 后不追补、不盘中应用。 |
| INV-RU-09 | 移出品种：`CLOSE`/保护单/手工平仓全放行；`OPEN`、加仓、反手开仓、`OPEN_LIMIT`、活动 resting 新开全部阻断；既有 PENDING OPEN 取消；生效后迟到的成交只让持仓进入 exit-only，绝不放行新开。 |
| INV-RU-10 | 订阅释放必须同时满足：不在目标 active/exit-only；**本实例/当前绑定 account_id** 对符号无持仓（无活动 ownership、本实例 `positions.quantity=0`、成交/订单投影已收敛）；无本实例+account 该符号的 PENDING/EXECUTING/UNKNOWN intent、未终态订单/outbox、活动保护单；无法确认本实例仓位/投影即保留。**不要求账号级柜台持仓为零**：其他策略/手工仓不得阻塞本实例释放，也不作为本实例已清仓证据（CTP POSITION demand 自行保有行情）；释放幂等，先释放后重试不重复。 |
| INV-RU-11 | 全局失败：保留旧成员与旧订阅，允许退出/保护，取消全部 PENDING OPEN，阻断所有新开；下一次成功应用生效日前不得解除；缺失快照/错过边界同样进入该状态。 |
| INV-RU-12 | 重启/重放不补历史入场：子任务从 DB 冻结状态、ownership、水位恢复，只对当前/未来生效日应用；按 `revision` 幂等；不允许重复入场、重复释放、重复 risk/audit。 |
| INV-RU-13 | CODE 不能绕过门禁；SDK 只提供只读名单/元数据；static CODE/SDK 旧行为不变；auto CODE 需显式调用新 API 或新版本，父进程拒绝越权 open。 |
| INV-RU-14 | 回测与实盘共用同一 policy/resolver/gate 纯函数；auto 回测按交易日历窗口逐日重建，warmup 不评估/不下单；static 走旧路径。 |
| INV-RU-15 | auto 回测不构造全候选 union bars/events；按生效窗口、持仓与退出需求流式加载；内存预算失败为显式 `FAILED`，不 OOM、不静默降级。 |
| INV-RU-16 | scan 对 auto 一律 422；auto 回测必须带起止日期且不带客户端 symbols；回测报告固化 policy、摘要与逐日 artifact，旧报告不补字段。 |
| INV-RU-17 | 全部交易日/生效日计算走 `common.trading_calendar`/`trading_day_of`，本地 `datetime.now()`，不手写 +8/周末+1；universe API 无 `account_id` 入参，快照不含账户数据；实例接口按 owner/admin 过滤。 |
| INV-RU-18 | 新 migration 的 downgrade 在存在 auto 实例状态或快照时 fail-closed 拒绝；被 application 引用的 snapshot 永不清理，自动清理只删未有引用的过期快照。 |

## 2. Universe Policy 精确契约

在 PLAN 的 `universe` 中扩展；PLAN 其余字段与规则不变：

```json
{
  "mode": "auto_turnover",
  "eligibility_groups": ["RETAIL"],
  "window_trading_days": 20,
  "min_avg_turnover_yuan": 2000000000,
  "evaluation": "after_close",
  "effective": "next_trading_day_first_session",
  "removed_policy": "exit_only"
}
```

- `mode` 必填，仅 `symbols|auto_turnover`。static 形态保持 `{"mode":"symbols","symbols":[...]}`，不得出现任何 auto 字段。
- auto 允许且仅允许上述 7 键；`eligibility_groups` 默认 `["RETAIL"]`，非空、去重、只能是 `RETAIL|GATE_100K|GATE_500K`，规范化按该枚举顺序；`UNKNOWN` 非法。`window_trading_days` 默认 20，整数 `1..250`（bool 拒绝）；`min_avg_turnover_yuan` 默认 `2000000000`，整数 `1..10^15`。`evaluation/effective/removed_policy` 缺省分别补 `after_close`、`next_trading_day_first_session`、`exit_only`；给其他值 422。UI 的“亿元两位小数”由前端乘 1e8 转整数元，后端不接收浮点金额。
- 422 码：`UNIVERSE_POLICY_INVALID`（结构/未知字段/互斥）、`UNIVERSE_GROUP_UNSUPPORTED`、`UNIVERSE_WINDOW_INVALID`、`UNIVERSE_THRESHOLD_INVALID`；错误体沿用 `detail={code,message,context,path}`。
- `policy_hash = sha256_hex(canon_json(normalized_universe))`；`plan_hash = sha256_hex(canon_json(normalized_plan))`，复用 `strategy_contract.canon_json`（键排序、无空白、UTF-8）。static 规范化不加默认键，因此原 hash 不变。
- IR：`universe` 必须与 PLAN 规范化后的对象完全相等（不只是 symbols 集合）；IR 规则 `symbols: null` 表示动态全量，显式列表可为任意已注册品种（未来成员可不在列表，规则自然只跑其子集）；auto 时 `required_data(plan)` 返回 `[]` 并带 `dynamic=true`，调用方不得把空列表当“无需数据”。static `required_data` 原样。
- CODE：同一 PLAN 结构，`entrypoints` 与 rule id 对应关系不变。`plan_subscriptions` 对 auto 返回空；实例订阅由应用状态维护；static 仍由 PLAN symbols 推导。
- `runtime_config`：auto 写 `{"mode":"auto_turnover","policy":{...}}`，不写 `symbols`；live/backtest 运行时的符号集合只能来自实例 membership state/`UniverseGate`，不得从 `universe.symbols` 或订阅反推成员；static 的 `runtime_config` 字节级保持原状。
- 版本：允许新版本改变 universe policy（改规则=新版本），不影响运行实例/历史报告；不需要为 auto 新增版本列，policy 在 `plan` 中。

## 3. 共享 Resolver 与 Preview

入口：`trading/domain/universe/`（纯策略/窗口/排序/状态类型，无 IO）+ `trading/application/strategy/universe/resolver.py`（数据与日历编排）。`router/market.py:214` 的辅助函数收窄为市场页展示；不再被 resolver/backtest/live 引用。

流程（live/preview/backtest 同源）：

1. `catalog`：`known_symbols()` − `NO_SOURCE_SYMBOLS`；`classify_exchange_eligibility`、`get_instrument(symbol).multiplier`、映射 `effective_date` 组成 `catalog_digest`。auto 必须走**严格目录加载**：`instrument_catalog.json` 缺失/不可读/解析失败或注册表无法完整构建 → 全局 `UNIVERSE_CATALOG_UNAVAILABLE`；**不得沿用 `_load_catalog()` 的空表/仅内置表静默回退**（市场页旧行为可保留，A 在 `common/instrument_registry.py` 增严格入口供 resolver 使用）。当前资格映射是静态事实，见 §0.3。
2. 用 `trading_day_of(now)` 与 `previous_trading_day` 生成 `[D-(N-1), …, D]`；D 非交易日 → 422/不评估。日历缺失 → 全局错误，禁止退化为“仅周末”。
3. 每候选读 `load_bars_range(symbol,"day", ts in [window_start 00:00, D+1 00:00))`；按 `bar.ts.date()` 分桶（日线 ts 为交易日 00:00）；只取 `<= D`，不看未来。忽略窗口外/非交易日行，窗口内重复桶即 `DUPLICATE_DAY_BAR`；缺键 `MISSING_DAY_BAR`；`close` 非有限/≤0、`volume` 非有限/<0、multiplier≤0 → `INVALID_DAY_BAR`；读文件失败单品种 `DATA_READ_ERROR`。观察值完整落 item。
4. 选组：未选组 `GROUP_NOT_SELECTED`；未知组 `GROUP_UNKNOWN`；无行情源 `NO_SOURCE`；元数据缺 `NO_INSTRUMENT_METADATA`；无数据 `NO_DAY_DATA`；不足 N 天 `INSUFFICIENT_HISTORY`；达到窗口但不足阈值 `THRESHOLD_NOT_MET`；通过 `MEMBER`。每品种都有 item 与原因。`evaluated_count>0` 且全员低于阈值才是合法零成员；`evaluated_count==0`（含全候选无 D 日数据、无完整窗口、全 I/O 失败）一律全局数据失败，不落零成员快照。
5. 快照排序：`members` 按 `(-total_turnover_yuan, symbol)`（同现市场排名展示习惯）；items 按 symbol；exclusions 按 symbol；集合本身无排名含义。`avg_turnover_yuan` 用 Decimal 除法仅展示，item 保存原始观察、total、窗口、乘数、inputs_digest；`input_digest` 覆盖观察值与 catalog。
6. 全局错误分类：日历/目录/数据根不可用、资格映射缺失、`evaluated_count==0`（全候选无数据/不足窗口/全 I/O 失败）、DB 写失败；单品种解析/缺失/重复/阈值不入全局。

Preview：`POST /api/universe/preview` 仅对认证用户开放，无 owner/account 维度，不落库、不排期。`as_of_trading_day` 可省略：默认取最新 `maintenance_finalized` 日期；无 marker 则取已有最新快照；再没有则 422 `UNIVERSE_DATA_NOT_READY`。显式日期必须是交易日且 ≤ 最新 finalized 日；否则 422 `UNIVERSE_AS_OF_INVALID`。若同 `(policy_hash, as_of)` 已有快照，返回该快照并标 `source="stored"`（保证预览=实际应用），否则 `source="computed"`。响应字段：`policy,policy_hash,as_of_trading_day,effective_trading_day,evaluated_at,catalog_digest,input_digest,snapshot_hash,source,members[{symbol,name,group,group_label,avg_turnover_yuan,total_turnover_yuan,observed_days,window_start_day,window_end_day}],exclusions[{symbol,name,reason_code,reason_text,missing_days}],counts{registered,in_selected_groups,evaluated,members,excluded}`；所有 `*_yuan` 用十进制字符串避免浮点失真，前端换算亿元两位展示。成员按分数降序，前端不得把它当排名/生效名单。`counts.evaluated==0` 返回 503 `UNIVERSE_DATA_UNAVAILABLE`，不返回 0 成员伪快照；至少一候选完成窗口而全员低于阈值才返回合法空 `members=[]`。

## 4. 持久化

新迁移 `backend/migrations/versions/c2d3e4f5a6b7_rolling_universe.py`，`down_revision="b1c2d3e4f5a6"`（当前 head）。模型追加到 `trading/infrastructure/persistence/models.py`：

| 表 | 关键列/约束 |
|---|---|
| `universe_snapshots` | `id bigserial PK`；`policy_hash char(64)`；`as_of_trading_day/effective_trading_day date`；`policy JSONB`；`members JSONB`；`member_count/candidate_count int`；`catalog_digest/input_digest/snapshot_hash char(64)`；`evaluated_at timestamptz`；`created_at`；**UNIQUE(policy_hash,as_of_trading_day)**，`snapshot_hash` unique；`effective` 必须由应用校验为 `next_trading_day(as_of)`。`snapshot_hash = sha256_hex({schema_version:1,policy_hash,as_of,effective,catalog_digest,input_digest,members,exclusions:[{symbol,code}],scores:[{symbol,total_turnover_yuan,observed_days}]})`。 |
| `universe_snapshot_items` | `snapshot_id FK ON DELETE CASCADE`；`symbol`；`eligibility_group`；`decision`（`MEMBER/EXCLUDED/NOT_CANDIDATE`）；`reason_code/detail`；`multiplier`；`observed_days`；`total_turnover_yuan/avg_turnover_yuan text`；`threshold_yuan bigint`；`window_start/end date`；`window_bars JSONB`（compact close/volume/交易日）；`input_digest`；UNIQUE(snapshot_id,symbol)。 |
| `strategy_instance_universes` | `instance_id PK FK strategy_instances(instance_id) ON DELETE CASCADE`；`policy_hash`；`policy JSONB`；`current_application_id`；`staged_application_id`；`initialized_at`；`initial_seed_allowed bool not null default true`；`active_symbols/exit_only_symbols/staged_members/staged_removed JSONB`；`entry_blocked bool`；`entry_blocked_reason`；`revision int`；`last_evaluated_for date`；`updated_at`。**保存实例当前/预置状态与单调 revision**，是 CTP 之外运行时的权威。 |
| `strategy_instance_universe_applications` | `id bigserial`；`instance_id FK CASCADE`；`snapshot_id nullable FK RESTRICT`；`policy_hash/as_of/effective`；`status`（`PENDING/APPLIED/BLOCKED_GLOBAL/MISSED/CANCELLED/SUPERSEDED`）；`target_members JSONB`（生效目标，已扣除 `deferred_members`）；`deferred_members JSONB`；`applied_active/applied_exit_only JSONB`；`reason/error`；`staged_at/applied_at/created_at`；**UNIQUE(instance_id,effective_trading_day)**；每实例每日最多一行，协调器 CAS 更新；`snapshot_id` 为空即全局失败/未就绪。 |
| `strategy_instance_universe_releases` | `instance_id`，`symbol`，`removed_effective_day`，`released_at`，`reason`；UNIQUE(instance_id,symbol,removed_effective_day)；用于“已移出 · 订阅已释放”与审计。 |

- **引用关系**：version/plan 只携带 policy（不引用 snapshot）；实例的 application 引用 snapshot；多个实例共享同 policy 快照；backtest 不读写这些表，只记录 policy_hash/catalog_digest/timeline hash 与 artifact（数据可变，历史重跑可能不同）。
- **幂等**：插入 snapshot `ON CONFLICT (policy_hash,as_of) DO NOTHING` 后回读既有；application 插入/状态迁移用唯一键+条件 UPDATE（`WHERE status='PENDING'`）；同一 revision 的事件/审计只发一次。重跑调度器、双 worker 并发均不产生第二份快照或第二次应用。
- **保留**：application/release 随实例删除；snapshot 永不级联删除。无引用且 `created_at < now()-730d` 可由协调器清理，被引用快照永久保留。downgrade：存在任何 `strategy_instance_universes` 或 `universe_snapshots` 行即 `RuntimeError` 拒绝；空库才 drop。加入 `regression-mig.txt`，并按 MIG 门禁实测 upgrade/downgrade。
- **不变量**：不新增 `strategy_instances` 列；订阅仍由 `strategy_instances.subscriptions` 驱动 CTP，`universe_state` 事务内同步更新，避免跨表不一致窗口。实例列表通过 join/存在性标 `universe_mode`。

## 5. 回测设计（IR + CODE）

**时间轴与门禁。** 先由 `domain/universe/timeline.py` 按 `start_date..end_date` 中每个交易日 T 评估 `as_of=previous_trading_day(T)`，得到 `effective=T` 的 `active/entry_blocked`；T 前一日无可用评估则 `active=∅`、`entry_blocked=true`。全局失败日 D：保留上份 active、T 标记 `entry_blocked=true`，记 degraded day；下一成功评估才恢复。零成员合法，不等于 blocked。夜盘/周五用 `trading_day_of(bar.ts)` 归日（周五 21:00 根归周一）。**同一 `UniverseGate` 纯类**同时服务 live/runtime 与回测；所有信号/执行层以 bar 的交易日取状态，绝不用“当前时钟”。

**数据与内存。** 只对成员评估所需 day bars 全候选加载（小）。分钟数据不按“候选并集×全区间”装配：`rolling_replay.py` 用每 `(symbol,tf)` 的惰性迭代器 + 最小堆重放，只在以下区间产出：active 窗口、entry 前 N 根 warmup、移出后持仓/未终态单的 exit-only 区间。进入 active 前加载 warmup 到 indicator cache，不调用规则/不产生状态机或订单；warmup 使用同一 roll_adjust/contract 映射，不获准进入 `signal_bars/execution_bars` 时间轴。成员加入时注入 warmup 并预热（IR 新增只读 `IrRuntime.preload`，CODE 复用 `StrategyRuntime.preload`）；warmup 不足只按真实可用 bar 预热，指标不足按现有 UNKNOWN/缺口语义，不补造，报告记录期望/实际 warmup 根数；static IR 仍拒绝 `warmup_bars>0`，rolling 允许 IR/CODE 传 `warmup_bars`（0..1000，须有 start_date）。移出后继续喂 bar 直到 runtime 报告无仓且无活动/未知 intent/订单，随后停止该 symbol 流；不等待全区间。事件流不保存全量 list，只为活跃/仅平仓 symbol 保留有界指标/tick 状态。先用日线算出的 membership timeline 求最大并发活跃数，按“活跃上限×每根大小×窗口”估算常驻，超预算直接 `FAILED` `ROLLING_BACKTEST_MEMORY_LIMIT`，不靠 OOM；预算 `ATS_ROLLING_BACKTEST_BUDGET_MB` 默认 1536（必须低于 worker 实际硬上限，B 批校准）；验收要求 86 候选 fixture 峰值内存不随未激活候选线性增长。

**IR 事件源。** 当前 `IrBacktestEngine.build_events` 按 `ir["universe"]["symbols"]` 枚举事件；auto 改为以 resolved candidate union + timeline 枚举，`rule.symbols=null` 的规则只对当日 active/exit-only 的订阅窗口生成信号事件，显式 `rule.symbols` 仍先与该集相交。live 的 `IrRuntime` 同理改读 `UniverseGate`/`live.symbols`，不得回读 `universe.symbols`（auto 的 IR universe 中不存在该键）。

**门禁分层。** 回测在 (a) IR/CODE 信号→intent 产生处、(b) 执行/撮合前两处使用 `exit_only`：OPEN/OPEN_LIMIT/加仓/反手开仓在生效日 T 后拒绝并记 `INTENT_REJECTED/UNIVERSE_EXIT_ONLY`；PENDING OPEN 在 T 首根前取消；resting OPEN 撤单；CLOSE/保护单/部分平仓放行；已有持仓按规则出场。反手若规则是“先 CLOSE 再 OPEN”，只允许 CLOSE；不得用 `reverse`（v1 恒 false）绕过。仅平仓符号不进 `active`，即便重新满足阈值也只在下一个生效日重入。回测中“订阅释放”无真实 CTP，仅在报告记录 `exit_only_held_at_end` 与未平原因。

**CODE 运行时契约。** SDK（`strategy_sdk.py`，A 批）新增只读：
- `ctx.membership() -> MembershipView(active:frozenset[str], exit_only:frozenset[str], staged:frozenset[str], entry_blocked:bool, effective_trading_day:date|None)`；
- `ctx.instrument(symbol) -> InstrumentView|None`（`symbol,name,exchange,multiplier,tick_size,margin_rate` 均为不可变/Decimal 字符串语义）；
- `ctx.instruments() -> Mapping[str, InstrumentView]`（当前已订阅的 active/exit-only/staged 符号全集）。
父进程在每次 bar 的 worker context 中写入 `universe` 与 `instruments`，worker 只读缓存；`on_start` 使用初始快照；不暴露 DB/文件/日历时钟。static 计划下 `active`=订阅集合、`staged/exit_only=∅`、`entry_blocked=false`，不改变旧行为。**既有 CODE 不自动适配**：写死的 `INSTRUMENTS` 不因新成员变化；旧 static 版本继续原样运行；要自动跟踪须新建版本并改为 `ctx.instrument(...)`/`ctx.membership()`，不在父进程注入或改写用户模块。父进程门禁是最终权威，SDK 只是让正确代码知道边界。回测与 live 适配器实现同一接口；auto 的 R-09 dry-run 使用固定合成样本（如 `rb/i/TA`，标记 active）而非真实名单，不连线、不产生交易、不视为兜底（A 批 `dry_run/{gate,dry_run_samples,strategy_dry_run}.py`）。自定义 CODE/IR 的 auto 计划仍走同一 PLAN 校验与 entrypoint 对应；模板入口与模板 auto API 已按用户 2026-12-26 决策彻底移除，auto 仅由 `plan.universe` 创建。

**报告与失败。** `report.config.universe_policy`、`universe.policy_hash/catalog_digest/timeline_hash/member_union_count/adjustment_count/blocked_windows/degraded_days`；逐日完整成员（含分数、原因、变更）写 `backend/data/backtest/{run_id}/universe_timeline.json.gz`，`GET /api/backtest/runs/{run_id}/universe` 读取，缺失返回 404 不伪造；旧报告/static 不产生该字段。`POST /api/backtest/jobs` 对 auto：`symbols` 必须省略/空（否则 422 `UNIVERSE_SYMBOLS_FORBIDDEN`），`start_date/end_date` 必填（422 `ROLLING_BACKTEST_RANGE_REQUIRED`）；server 从版本冻结 plan 取 policy；`BacktestJobSpec` 新增 `universe_policy: dict|None`（auto 规范化值，static None；`from_dict` 旧快照默认 None/static），auto 时 `symbols=()` 合法且不进入请求快照；`BacktestRun.universe` 创建时写 `[]`、worker 解析后写候选并集（仅展示/审计，不是输入）；worker 解析后把候选/成员集合写入报告，不把客户端品种当输入。static 请求校验/报告保持现状；IR static `symbols==plan.symbols` 断言仅对 static 生效。`/api/backtest/scan` 在版本为 auto 时 422 `UNIVERSE_SCAN_UNSUPPORTED`，不启动候选。数据加载失败：单品种缺失=排除；日历缺失/无法确定交易日=任务 `FAILED`；单日 `evaluated_count==0`=degraded+次日 blocked，不把回测结果伪装成零成员；全区间无任一成功评估=任务 `FAILED` `UNIVERSE_NO_EVALUABLE_DAY`。2026 封存仅约束验收/研究运行（见 §0.7）。

## 6. 实盘执行、调度与恢复

**每日评估在 `strategy_core` 的独立协调协程运行**（`processes/strategy_core_universe.py`，随 supervisor 启动；不新增 compose 服务），每 5s：
1. 读 `DATA_ROOT/universe/maintenance_finalized.json`（C 批由 `maintenance` 在 core finalize/build 成功后原子写；即使 verify 失败也写，只要 day 数据已 final；include `trading_day, finalized_at, verify_ok`）。仅当 `marker.trading_day == trading_day_of(now)`（且 `now` 已在收盘后）才评估；无当日 marker、周末/节假日、旧 marker 都不评估、不重评，绝不把旧数据当今日。
2. 枚举所有 auto 实例/策略的不同 `policy_hash`，按 `as_of=marker.trading_day` 调 resolver；写 snapshot（幂等）。若 `now >= first_session_boundary(E)` 则不再为 E 新建 application（仅持久化快照/审计，下一日再评估）。
3. 对每个 active auto 实例 upsert E 的 application：有 snapshot 且（`now < cutoff(E)` 或 `staged_at < cutoff(E)`）→ `PENDING`；无 snapshot、cutoff 前未确认预置、或 E<当前交易日 → `BLOCKED_GLOBAL`/`MISSED`（`PENDING` 只在 cutoff 前可补到；新实例从创建/启动时的初始化规则进入，见下）。运行任务在 cutoff 前完成预置后写 `staged_at`；cutoff 到了但该 E 仍无已确认 staged 的 `PENDING`，由协调器/任务按全局失败处理。
4. 观察/日志：每 policy 每日一条 `universe.snapshot.created/failed`；每实例 application 状态迁移写 `audit_log` 与 `strategy_logs`；全局失败/错过边界写 risk/alert（去重到 `(instance,E,code)`），不按 bar 刷写。

`first_session_boundary(E) = previous_trading_day(E) 的 21:00`；`staging_cutoff(E) = boundary(E) - 30min`（20:30）。均本地 `datetime`，与 `trading_day_of` 同源；夜盘/周五夜盘在 21:00 进入 E，无夜盘品种也提前预置、不会提前交易。`E = next_trading_day(D)`。`DATA_ROOT` 由 `parquet_store.DATA_ROOT` 同源注入。evaluation/staging 目标 16:35 前完成，20:30 是硬截止；有 marker 后评估会尽快触发，不等到 20:30。

**预置（staging）而非盘初重启。** `PENDING` 出现后（目标 16:35，最迟 cutoff），`strategy_core` 让该实例任务优雅重启一次：先 flush 当前状态/ownership/outbox，再从 DB 重新加载 `runtime_config + universe state`。此时订阅集合扩展为 `current active ∪ current exit-only ∪ pending additions`（**只提前订阅行情，不授权开仓**），worker 初始化/历史预热包含待纳入符号；CTP demand 随 `subscriptions` 自然提前取到夜盘数据。运行时的 `UniverseGate` 同时持有“当前”与“待生效 E”两套名单：bar 的 `trading_day_of(bar.ts) < E` 用当前名单，`>= E` 用待生效名单。这样 21:00 首根到来时无需再换 worker，也不会出现 21:00:00 旧名单抢跑。**对已确定移除的符号，在预置成功时就把 PENDING OPEN 取消、对 resting OPEN 写 CANCEL outbox，不等 21:00**（收盘后无成交，提前撤单消除开盘竞价成交竞态）；CLOSE/保护不变。**新增符号若历史/预热加载失败，仅取消该符号本次纳入**（写 `ADD_DEFERRED` 审计，写入 application `deferred_members`、从 pending additions/subscriptions 移除并重算 revision），不拖垮整个实例；若既有持仓符号的恢复/历史校验失败，实例 fail-closed：保留订阅、阻断全部新开并保持退出/保护，告警。**重启失败/超时**：`staged_at` 只能由任务在 cutoff 前确认；cutoff 后即使加载完成也不得确认，转入 blocked。任务保持旧名单且 gate 对“应切换交易日但未加载新名单”一律 `entry_blocked=UNIVERSE_SYNC_REQUIRED`，取消旧 PENDING OPEN，直到成功重载；不得用旧 active 在 E 继续开仓。
**初始化**：仅对 `current_application_id IS NULL AND initial_seed_allowed`（从未成功应用、也从未在边界失败）的新实例：若存在 E==`trading_day_of(now)` 且 `as_of==previous_trading_day(E)` 的最新 READY 快照，把该 E 的 PENDING（如有）推进为 APPLIED、否则新建，并作为初始生效名单（可在盘中启动；这是实例初始化，不是盘中换名单）；若仅有未来 E 的快照则预置；否则 active=∅、entry_blocked=`UNIVERSE_SNAPSHOT_MISSING`。首次应用、首次进入 BLOCKED/MISSED 即把 `initial_seed_allowed` 置 false，之后启动只能按已有 application 恢复或等新 PENDING，不得再用“E==今天 的 READY 快照”初始化的捷径。**auto 实例允许运行期 0 成员、0 订阅**：启动 RUNNING 但不消费 bar、不开新仓；已有持仓时 active 可为空而 exit-only 非空；不得因空订阅报错/停止实例。已初始化实例重启恢复：E==当前交易日且 `staged_at < cutoff(E)` 的 `PENDING` 可完成应用；E<当前或未在 cutoff 前确认 staged 的 PENDING 转 `MISSED`，不追补；没有当前 application 且无有效待生效快照就保持 blocked。

**退出与释放。** 到 E，目标 `members` 替换 active；`旧 active − 新 active` 及旧 exit-only 中仍有仓/未终态单者进入 exit-only。进入时对所有移除符号：取消 PENDING OPEN；对 resting OPEN 写 CANCEL outbox（`reason=UNIVERSE_REMOVED`）；CLOSE/保护/部分平仓不动；记录 `UNIVERSE_ENTRY_BLOCKED/UNIVERSE_REMOVED` 状态事件。监看循环在每轮与每次 callback 后检查每个 exit-only：条件满足 INV-RU-10（含无未终态 outbox）才在事务内从 exit_only/subscriptions 删除、写 `released_at`/revision，并在运行中原地移除该 symbol 的 bar 输入/状态（不重启任务、不打断其他 active 符号；worker 残留符号元数据只在下次重启清理）；任一检查异常/未知保持订阅，下轮重试。CTP 侧 `strategy_contracts()` 只读 DB `subscriptions`，pending orders/position/protective 另有独立 demand source；释放后若还有真实持仓，`POSITION` demand 仍会持有合约，不依赖本功能“释放”来撤行情。释放按**本实例+当前绑定 account_id** 判定：无活动 ownership、本实例/账户 `positions.quantity=0`、成交/订单投影收敛且无上述活动单；**不要求账号级柜台持仓为零**——其他策略/手工仓无法归属本实例，既不得阻塞释放，也不得当作本实例已清仓的证据（`POSITION` demand 仍持有实际合约）；无法确认本实例仓位/投影则 fail-closed 保留订阅。迟到的已提交开仓单成交：本轮为 exit-only 持仓，继续按策略退出，不释放、不追加开仓。

**失败与恢复。** 全局数据/快照失败可重试到 cutoff，到点仍失败则进入全局 blocked；若日历本身不可用/无法确定 E，则立即全局 blocked（不等 cutoff），不等下一交易日猜测。其余全局失败/快照缺失/错过 cutoff：在 cutoff（最迟 T 首根前）进入全局 `entry_blocked`（`UNIVERSE_BLOCKED`/`UNIVERSE_SNAPSHOT_MISSING`），提前取消全部 PENDING OPEN 与 resting OPEN（不等 21:00 竞态），保留 CLOSE/保护/手工平仓和现有订阅；不释放持仓；下一成功快照必须在其未来 E 的 cutoff 前预置并应用，才解除。`BLOCKED_GLOBAL` 若在 cutoff 前补到 snapshot 且完成预置可转 `PENDING`；cutoff 后到达的快照只落快照，不转入本 E，过期转 `MISSED`，不追补。重启：`revision` 与 `active/exit_only/staged/blocked` 从 DB 读取；`UniverseGate` 以当前 DB 重算；应用/释放/取消均先事务成功再产生 outbox；outbox 由既有重试收敛；重复启动/重复协调只命中唯一约束/CAS。实例停止：任务 flush 后退出，CTP 因 status 非 active 不再取 strategy demand，subscriptions 可保留供重启；删除实例由 FK 级联清理状态/application/release，快照保留。**不排空全部符号**：DRAINING/用户 stop 才走原有全实例减仓；本功能全局失败只禁新开，不清仓、不停实例、不取消 CLOSE。

**可观测/告警。** 审计动作：`universe.snapshot.created/failed`、`universe.application.staged/applied/blocked/missed/released/deferred`、`strategy.universe.released`；实例日志人类可读中文；状态事件沿用 `strategy_state_events`（新增 `UNIVERSE_*` type，带 `instance_id/account_id/application_id/effective_trading_day/symbol/reason`，按 revision 幂等）；`strategy_state`/`RuntimeState` 暴露 blocked/exit-only。`/healthz` 不需新 worker；协调器异常/无 marker 由 strategy_core 日志 + risk/audit 告警；不新增 Prometheus。级别：全局失败/错过 cutoff/应撤未知/释放不可确认 = P1 risk；符号级排除按日聚合、新增符号 deferred = WARNING/P2；不逐 bar 发。API/监控显示 blocked 原因、pending、exit-only、released、无名单/零成员的区别。

## 7. API 契约

统一沿用 `CurrentUser` cookie 会话、`detail={code,message,context}`；实例接口 owner/admin（不可见返回 404）；admin 可看全部，无 `account_id` 入参。快照/preview 对任意登录用户只读，内容为公共行情，不返回 owner/account。新增路由 `trading/router/universe.py`（A 批），在 `processes/api_dashboard.py` 注册。

| 方法与路径 | 行为/响应 |
|---|---|
| `GET /api/universe/catalog` | 组枚举（`RETAIL`→“散户可做/无交易所适当性门槛”、`GATE_100K`、`GATE_500K`）、`UNKNOWN` 不可选、默认 policy、窗口/金额边界、资格映射生效日/来源；不返回 default40。 |
| `POST /api/universe/preview` | §3；不落库；`as_of` 非法/未 ready 422；数据根/日历不可用或 `evaluated_count==0` 503 `UNIVERSE_DATA_UNAVAILABLE`；单品种缺失 200+exclusions。 |
| `GET /api/universe/snapshots?policy_hash=&as_of=&limit=` / `GET /api/universe/snapshots/{id}` | 历史/明细（items、bars、scores、exclusions）；任意登录用户；非法/不存在 404；分页 1..200。 |
| `GET /api/strategies/instances/{id}/universe` | 当前 `active`/`exit_only`/`staged`（待生效）、`entry_blocked+reason`、`current`/`pending` application（含快照成员与分数、差异 entered/removed）、`released[]`（含 `released_at`）、`subscriptions`、`revision`、`last_evaluated_for`；`active/exit_only/entered/removed/released` 数组按 symbol 升序，成员分数从快照读取；无 row 的 static 实例 422 `UNIVERSE_NOT_APPLICABLE`。 |
| `GET /api/strategies/instances/{id}/universe/history?limit=` | applications/releases 状态流水，owner/admin。 |
| `POST /api/strategies/{id}/instances` | auto 版本不接受 `subscriptions`（非空 422 `UNIVERSE_SUBSCRIPTIONS_DERIVED`）；static 原校验不变。返回新增 `universe_mode/status`。 |
| `GET /api/strategies/instances` | 每行加 `universe_mode: auto_turnover|symbols|None`、`universe_status` 摘要；旧行按 symbols。 |
| `POST /api/strategies`、`POST /api/strategies/{id}/versions`、`.../plan/validate`、`.../ir/validate` | 接受 §2 auto universe；校验响应新增 `universe_policy/policy_hash/dynamic_required_data`；static 旧响应字段保持。 |
| `GET /api/strategies/{id}`、版本、实例 | 原样带出冻结的 plan/policy；new version 可改 policy（不影响运行实例）。 |
| `POST /api/backtest/jobs` | auto：禁 symbols（422）、起止必填（422）、warmup 可给 IR/CODE；返回不变 202。static 不变。 |
| `GET /api/backtest/runs` / `{run_id}` | 新增派生 `universe_mode/universe_policy/universe_summary`；旧行缺字段即 static/不补；auto 待跑显示“名单生成中”。 |
| `GET /api/backtest/runs/{run_id}/universe` | 逐日名单（members/scores/exclusions/changes/blocked/degraded）与 policy/hash；static/旧报告 422 `UNIVERSE_NOT_APPLICABLE`，artifact 缺失 404。 |
| `POST /api/backtest/scan` | auto 策略 422 `UNIVERSE_SCAN_UNSUPPORTED`（即使请求带 symbols）；static 原样。 |

422 关键码：`UNIVERSE_POLICY_INVALID`、`UNIVERSE_GROUP_UNSUPPORTED`、`UNIVERSE_WINDOW_INVALID`、`UNIVERSE_THRESHOLD_INVALID`、`UNIVERSE_SYMBOLS_FORBIDDEN`、`UNIVERSE_SUBSCRIPTIONS_DERIVED`、`UNIVERSE_SCAN_UNSUPPORTED`、`UNIVERSE_AS_OF_INVALID`、`ROLLING_BACKTEST_RANGE_REQUIRED`、`UNIVERSE_DATA_NOT_READY`。所有 `error_code` 在 UI 映射为中文下一步，不显示原始堆栈/内部键。

## 8. 前端/UI 契约

使用 `rolling-universe-ui-plan.md` 的文案与布局，以下为需后端保证的字段与交互：

- **向导**：品种来源二选一（手选/自动跟踪）；选中自动时隐藏品种树和 default40，只显示准入分组（默认仅散户可做，选门槛组显示“不校验账号权限”警告）、窗口、门槛（亿元两位→整数元）、只读评估/生效说明、参考名单。参考名单只展示 `members` 与可折叠数据不足；空名单可创建；加载失败/未就绪仍可创建，但不得把旧数据标成最新；切换手动恢复旧勾选。CODE/IR 也走同一提交；自动不发送 `symbols`/手选订阅。（历史设计：模板入口与模板 auto API 已按用户 2026-12-26 决策彻底移除，当前仅内部默认 seed；见 UI plan 文首注记。）
- **策略详情/实例弹窗**：只读显示 policy；运行中/自动版本无手动订阅编辑；新建实例只提交版本+资金切片（不提交订阅）；切换手动/自动版本时切回原可编辑区。
- **监控**：新增“跟踪名单”只读卡，分别显示当前生效（分数/分组/生效日/数据截至）、待生效（新增/移出/生效日）、仅平仓（原因、退出中）、已移出已释放（`released_at`）、全局失败阻断（保持旧名单、暂停全部新开）、无名单/零成员（合法空态）、加载失败。不得根据列表空自行推断“已释放”；以 `released[]` 为准。`subscriptions` 是行情需求（含 staged 新成员、保留 exit-only 至释放），不是生效名单；UI 以 `/universe` 的 active/exit_only/staged/released 为准。订阅列原样保留但 auto 改为摘要。
- **回测**：自动版本隐藏/禁用品种树，切换策略时按 `current_version` 的 universe mode 重渲染；起止日期必填；列表/详情显示“自动跟踪 · 成员并集数 · 调整次数”，待运行显示“名单生成中”，不显示 `-` 当空；详情新增“跟踪名单”逐日区块（有调整/全部切换、展开成员与分数、移出标“仅平仓”、零成员日显式文案、blocked/degraded 提示），数据来自 `/runs/{id}/universe`，图表品种取“曾进入 ∪ 实际成交”；旧报告/static 不显示新术语。扫描按钮对 auto 可见但禁用+常驻说明，不弹窗不发请求；手动扫描不变。
- **共享层/边界**：快照、金额格式化、状态中文映射放 `frontend/src/lib/rollingUniverse.ts` 与 `components/RollingUniverse*.vue`；features 只走自己 `api/` 与 shared，不新增跨 feature 依赖；不改 `market` 三组/静态 default40 行为，仅复用组标签。新增文案先入 product 术语；1440/900/760、暗/亮、键盘/aria-live 与截图清单按 UI 计划执行。

## 9. 失败矩阵（节选）

| 条件 | 快照/live | 回测 |
|---|---|---|
| policy/组/窗口/金额非法、auto+symbols 混用 | 422，无行、无实例副作用 | 创建 422 / 不启动 |
| 当日 marker 缺失、maintenance 未 final、日历不可用 | 不写 snapshot；保持旧成员；数据失败重试到 cutoff、到点仍失败→全局 blocked；日历不可用→立即 blocked；告警；不评估旧日冒充今日 | 日历不可用：任务 FAILED；数据根不可用：degraded 日+次日 blocked |
| 单品种缺日/重复/坏值/乘数缺/低于阈值 | 仅该品种排除；已持有→E 起 exit-only | 同源排除；持仓按策略出；退出失败标记 `exit_only_held_at_end` |
| 合法零成员（≥1 候选完成窗口且全低于阈值） | 空 active；不是失败；有持仓则旧持仓 exit-only | 空名单日显式、不开仓 |
| `evaluated_count==0`（全候选无数据/无完整窗口/全 I/O） | 全局失败，不落零成员快照；保留旧成员并 blocked | degraded 日+次日 blocked；全区间无成功评估→`FAILED UNIVERSE_NO_EVALUABLE_DAY` |
| 快照写入成功但错过 cutoff/边界 | 已初始化/活跃实例不应用，`MISSED`/不可用；到 cutoff 预取消全部开仓单并 blocked；新实例可在首次启动按初始化规则使用当日快照；下一成功快照恢复 | 不适用（同时钟重建） |
| PENDING OPEN / resting OPEN 取消失败或未知 | 保持 exit-only+订阅；迟到成交→持仓；不释放；后续重试 | pending 取消；CLOSE/保护放行 |
| release 任一条件不可确认（本实例 ownership/Position/投影/订单/保护） | 保留订阅并重试；不显示已释放；账号级其他策略/手工持仓不阻塞 | 只记录未退出 |
| 新符号预热/历史失败 | 该符号本次不纳入（ADD_DEFERRED）；不拖垮；已持仓符号失败→实例 blocked/只减仓 | 排除/报告数据不足；不伪造 bar |
| 重启/重复协调/outbox 失败 | revision+CAS+唯一键；不重复入场/释放；未确认不迁移 | 重跑同一任务可复现 artifact/timeline hash（数据不变时） |
| auto scan / 客户端传 symbols / 非法日期 | 422；不落库 | 422 `UNIVERSE_SCAN_UNSUPPORTED`/`UNIVERSE_SYMBOLS_FORBIDDEN`/`ROLLING_BACKTEST_RANGE_REQUIRED` |

## 10. 非目标与待用户决定

**非目标**：账户验资/交易权限校验；top-N/排名门槛（配额上限不是策略筛选门槛，见 §10.1）；盘中重选；自动清仓或替代策略退出；错过后补录入场；`/scan` auto；PIT 注册表/资格/乘数历史；把 2026 封存硬编码进产品；默认池/default40 fallback；自动改写存量 CODE/静态计划；对已成交订单保证撤单；tick/盘中成交额预测；手工单滚入 universe；新监控服务。

**需用户/产品确认（最少）**：
1. **配额（已被用户 2026-12-26 决策取代）**：原建议 auto 实例不计“订阅品种数”配额、仍计实例数/账号限额；**用户已决定**将既有“单实例最大订阅品种数”`max_symbols_per_instance`（默认 10）应用到自动跟踪——快照仍保存全量合格成员，预览/自动回测/实盘生效名单按统计窗口（默认 20 日）日均成交额排名（`total_turnover_yuan` 降序、同额 symbol 升序）取前 N；0 允许空名单；管理员同样受自动上限；其他配额不变。实现契约见 `docs/features/strategy-ir-and-runtime.md §16`；此项不再待决。
2. **PIT 口径**：是否接受 v1 回测用当前注册表/资格映射/乘数并标注偏差；若研究要求严格 PIT，需另立版本化目录需求。
3. **新实例初始化**：建议允许“E=当日”的最近快照在启动时作为初始名单（可在盘中启动），无可用快照则空/阻断；若要求必须从下一交易日边界才开始，需改。
4. **新版本编辑体验**：API/版本模型支持新版本修改跟踪条件；是否 v1 在详情页开放编辑，还是仅新建策略/新建版本向导（UI 计划只覆盖向导）需确认。

## 11. 分批执行矩阵

| 批 | 依赖 | 文件范围（互斥） | 必须守住 | 验证/门禁 |
|---|---|---|---|---|
| **A 域/策略/解析/快照/API** | 无 | 新增 `domain/universe/**`、`application/strategy/universe/**`（所有新文件登记 `.module-boundaries.toml` 的 strategy 域）、`router/universe.py`；改 `strategy_plan/{validator.py,schema_v1.json}`、`strategy_ir/{validator.py,schema_v1.json}`、`strategy_sdk.py`（只读 View/Context 方法）、`common/instrument_registry.py`（仅增 auto 严格目录入口，不改旧回退）、`contract/{prepare.py,dto.py}`、`dry_run/{gate,dry_run_samples,strategy_dry_run}.py`、`instance/service.py`、`persistence/models.py`、新 migration、`processes/api_dashboard.py`；测试 `tests/domain/test_universe_policy.py`、`tests/application/test_universe_resolver.py`、`tests/processes/test_universe_api.py`、`tests/persistence/test_universe_migration.py` | INV-RU-01..07、17、18；static hash 逐位不变；不改 live/backtest 行为；auto dry-run 无副作用；迁移可升降级 | `bash scripts/agent/test.sh pytest tests/domain/test_universe_policy.py tests/application/test_universe_resolver.py tests/processes/test_universe_api.py -x`；`bash scripts/agent/test.sh mig`；domain/boundaries/ratchet；reviewer 必过 |
| **B 回测** | A 合入 | 新增 `application/strategy/backtest/rolling_{plan,replay,backtest,report,store}.py`（新文件登记 `.module-boundaries.toml` strategy 域；A 合入后串行追加）；改 `backtest_service.py`、`backtest.py`、`strategy_backtest.py`、`ir_backtest.py`、`strategy_runtime.py`(CODE 回测适配)、`processes/backtest_worker.py`、`processes/backtest_sandbox_worker.py`；测试 `tests/application/test_rolling_backtest.py`、`tests/processes/test_rolling_backtest_api.py`、`tests/processes/test_rolling_sdk.py` | INV-RU-08、09、13..16；static 结果/报告逐位不变；无全 union；同日历/门禁 | 目标 pytest（`bash scripts/agent/test.sh pytest tests/application/test_rolling_backtest.py tests/processes/test_rolling_backtest_api.py tests/processes/test_rolling_sdk.py -x`）；reviewer 必过；batch gate 跑受影响 R1 + `r0f`（最终一次） |
| **C 实盘/调度/运行恢复** | A 合入 | 新增 `processes/strategy_core_universe.py`；改 `processes/strategy_core*.py`、`processes/live_sandbox_worker.py`、`processes/maintenance.py`（只加 finalize marker）、`live/strategy_live_*`、`live/strategy_ir_*`、`live/strategy_live_runtime_helpers.py`、`router/strategies.py`、`instance/{query,lifecycle}.py`；测试 `tests/processes/test_universe_live_runtime.py`、`tests/processes/test_strategy_core_universe.py`、`tests/infrastructure/test_ctp_universe_demand.py` | INV-RU-08..13、17；DRAINING/recovery/ownership/无终态单保护；CTP demand 释放边界；不排空全部 | 目标 pytest（`bash scripts/agent/test.sh pytest tests/processes/test_universe_live_runtime.py tests/processes/test_strategy_core_universe.py tests/infrastructure/test_ctp_universe_demand.py -x`）；reviewer 必过；真实 CTP 属 T3，不冒充已过 |
| **D 前端/验收** | A 契约冻结；B/C 字段就绪后合验收（可先 mock） | `frontend/src/features/strategy/**`、`frontend/src/features/backtest/**`、`frontend/src/api/{strategies,backtest}.ts`、`frontend/src/lib/{rollingUniverse,strategy_ir,strategy_ir_build,strategy_ir_validate}.ts`、`frontend/src/components/RollingUniverse*.vue`、`frontend/tests/e2e/{rolling_universe_wizard,rolling_universe_monitor,backtest_rolling_universe}.spec.ts` | INV-RU-17 与 UI 文案/旧报告/手动对照；不新增跨 feature 边；不改变静态 UI | `cd frontend && npx vue-tsc -b`；`bash scripts/quality/ratchet.sh frontend`；`bash scripts/agent/test.sh r2`；受影响 E2E（`bash scripts/agent/test.sh e2e tests/e2e/rolling_universe_wizard.spec.ts ...`）；UI 审计 `bash scripts/test/ui_audit.sh rolling-universe-ui tests/e2e/rolling_universe_wizard.spec.ts tests/e2e/rolling_universe_monitor.spec.ts tests/e2e/backtest_rolling_universe.spec.ts`，ui 读 PNG 签收；全量 `r0f`/`mig` 只在最终门禁一次 |

新增交易/进程测试按 `test.md` 登记 `regression-r1*.txt`，迁移测试登记 `regression-mig.txt`。每批：实现前 1 页本批设计，只改本批范围；受影响测试通过后 reviewer 只审本批 diff；最多 2 轮修复；UI 批需 ui 签收和证据落盘；`.module-boundaries.toml` 由 A 先登记本批新文件、B 合入后串行登记自己的新文件（不并发改）；文档同批更新 `docs/features/{strategies,backtest,system-data-strategy,strategy-ir-and-runtime}.md` 对应行为；用户可见新术语先由 product 入 `docs/agents/product.md` 术语表。

## 12. 验收标准（W-RU）

| W-ID | 可执行验收（命令/操作 + 判定） |
|---|---|
| W-RU-01 | `bash scripts/agent/test.sh pytest tests/domain/test_universe_policy.py -x`：默认物化、互斥、转义/越界 422、组规范化/hash 稳定；static 既有 fixture 的 normalized plan 与 plan_hash 与改前逐位相等。 |
| W-RU-02 | `... tests/application/test_universe_resolver.py -x`：严格 N 日窗口、as-of 不带未来、缺失/重复/坏值、volume=0、边界 `total==threshold×N` vs 少 1 元、UNKNOWN、目录缺失的严格失败、全员低于阈值的合法空集、全候选无完整窗口/全 I/O 的全局失败（不落零成员快照）；成员/排除与 reason 精确断言。 |
| W-RU-03 | 同上：同一 policy/as_of 并发两次只得一 snapshot/items；不同 as_of 各一份；`snapshot_hash` 重算一致；mock catalog 变化不回写旧快照。 |
| W-RU-04 | `... tests/processes/test_universe_api.py -x`：preview `stored`/`computed`、非法 as_of 422、数据根/日历/`evaluated_count==0` 503、exclusions 200、无账号字段；未登录 401、普通用户可读、实例接口非 owner 404。 |
| W-RU-05 | `... tests/persistence/test_universe_migration.py -x`（MIG）：`alembic upgrade head` 建表/唯一键/索引；downgrade 有行拒绝、空库可降；`bash scripts/agent/test.sh mig` 通过。 |
| W-RU-06 | `bash scripts/agent/test.sh pytest tests/application/test_rolling_backtest.py -x`：synthetic 日历+day bars 的 entry/removal 生效日；周五 21:00 夜盘归周一；T 首根前不生效；零成员日；全局失败保留成员+次日 blocked；报告 timeline hash/artifact。 |
| W-RU-07 | 同上：移除后 PENDING OPEN 取消、resting OPEN 撤单、同向/加仓/反手开仓被拒、CLOSE/部分平/保护单成交；迟到成交 exit-only；`exit_only_held_at_end`。 |
| W-RU-08 | `... tests/processes/test_rolling_sdk.py -x` + 回测用例：`ctx.membership()/instrument()/instruments()` 在 live/回测/dry-run 同语义；static CODE 旧策略结果不变；auto CODE 必须用新 API 才能交易新成员，父进程拦越权 OPEN。 |
| W-RU-09 | 回测用例：86 候选合成数据，未激活候选不加载分钟全量，峰值预算内；超额预算返回 `FAILED ROLLING_BACKTEST_MEMORY_LIMIT`；auto scan 422、无 symbols/缺日期 422、warmup 不产生信号/成交；旧 static 报告逐位不变。 |
| W-RU-10 | `bash scripts/agent/test.sh pytest tests/processes/test_universe_live_runtime.py -x`：staging 后边界前订阅含新成员但开仓被拒；已确定移除的 PENDING/resting OPEN 在 20:30 前预取消；21:00 首根切换；周五→周一；cutoff 未预置→提前 block；未加载新状态时 gate blocked；不早于 E。 |
| W-RU-11 | 同上：移除即取消 PENDING/resting OPEN，CLOSE/保护放行；exit-only 本实例清仓且无活动/未知单才释放；unknown order/本实例成交投影未收敛均保留；他策略/手工账户持仓不阻塞释放；释放原地生效不重启、不打断其他 active 符号；重复 flush/重启不重复释放/入场。 |
| W-RU-12 | 同上 + `test_strategy_core_universe.py`：无 marker/全局失败/错过边界进入 blocked；旧成员保留、取消全部 PENDING OPEN、CLOSE 仍可；下一成功 E 恢复；重启从 revision/DB 恢复，无历史入场重放；blocked 后迟到快照/再次启动不得走初始化捷径，只有 `staged_at<cutoff` 的 PENDING 可恢复；cutoff 后到达快照不应用。 |
| W-RU-13 | `... tests/infrastructure/test_ctp_universe_demand.py`：staged 订阅进入 demand；release 后 strategy demand 移除、position/protective/pending demand 仍保留；重复协调幂等。 |
| W-RU-14 | `... tests/processes/test_strategy_core_universe.py -x` 的 API 组：实例 universe/history/字段；owner/admin/无 row static 422、auto 实例禁 subscriptions、列表 mode/status；422 code 映射。 |
| W-RU-15 | 前端：`cd frontend && npx vue-tsc -b && bash scripts/quality/ratchet.sh frontend`；`bash scripts/agent/test.sh r2`；E2E 自动向导/监控/回测 + 手动对照全绿；`bash scripts/test/ui_audit.sh rolling-universe-ui tests/e2e/rolling_universe_wizard.spec.ts tests/e2e/rolling_universe_monitor.spec.ts tests/e2e/backtest_rolling_universe.spec.ts` 的向导、详情、监控（生效/待生效/exit-only/释放/blocked/空/失败/窄屏）、回测时间线、旧报告截图经 ui 读 PNG 签收。 |
| W-RU-16 | 数据/研究核对（T3，人工证据）：preview `as_of=2024-11-08` 默认 policy；与 quant 冻结 PIT40 清单比对，记录是否一致；只记录/调查数据差异，**不得调阈值/窗口找回收益**；验证性回测一律 `end_date<=2025-12-31`。 |
| W-RU-17 | 交付门禁：`bash scripts/agent/test.sh r0f` 一次；`bash scripts/agent/test.sh mig` 一次（A 批迁移门禁运行；若后续批次未改 `migrations/**`/persistence 则复用证据，有改才重跑）；`python3 scripts/quality/domain_registry.py check`、`python3 scripts/quality/module_boundaries.py check`、`cd backend && PYTHONPATH=src lint-imports`、`bash scripts/quality/ratchet.sh backend`；static 回归（plan hash/报告/旧前端）0 failed；`docs/features/{strategies,backtest,system-data-strategy,strategy-ir-and-runtime}.md` 与 product 术语已同批更新；证据落 `backend/data/acceptance/<YYYYMMDD>/rolling-universe-ui/`。 |

**主要风险**：资格映射/注册表非 PIT 导致历史结论偏差；协调器/重启/通知竞态导致 21:00 抢跑或旧名单开仓；订阅释放判据过松或过严；流式回测改动面大于快照 API；配额缺失导致无上限订阅（已由 §10.1 的 2026-12-26 决策覆盖：自动名单受 `max_symbols_per_instance` 上限）。以上分别由 §0.3、C 批 staging+gate、INV-RU-10/11、B 批专项验收、§10.1 约束。
