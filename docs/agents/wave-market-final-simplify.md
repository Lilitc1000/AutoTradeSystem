# Wave S · 行情末根链路简化（设计评审页）

> 状态：待主 agent/用户确认 ｜ 角色：architect ｜ 日期：2026-12-11
> 结论一句话：**部分简化**——保留 T1 tick final；删除 CF-1 常驻容器与 Redis pending 状态机，把“TQ 迟到补根”降级为可选维护兜底；CTP 不新增 finalizer，复用 `flush_due` + 单写者。闭环后由 product 沉淀教训并删除本文件（git 历史保留）。

## 1. 结论与目标架构

| 问题 | 结论 |
|---|---|
| T1 与 CF-1 是否重叠 | **数据语义不重叠，缺口处理重叠**。T1 产 `source=tick` provisional（收盘即见）；CF-1 产 `source=tq` 定稿（TQ 迟到后补）。真正重复的是“发现末根缺口 + 跨进程协调”，不是两种 bar。 |
| 是否保留独立 finalizer + Redis pending | **不保留**。单写者 + 幂等 `append_bars` 已足够；pending 的 pending/real_gap/expired、退避、deadline、跨周末只服务于“跨进程重试”，而 tq_stream 的既有 final 路径与 repair 的“缺数据跳过”可替代。 |
| per-file flock | **保留**。tq_stream 与 repair/backfill 仍可能并发；锁已实现、成本低，且不应因删 CF 回退。但它不再是“CF 上线前提”。 |
| repair pending 抑制 | **删除**。改为“缺数据就 deferred、不 build；同一 symbol 失败/缺口日志进程内 30 分钟一条；dirty 保留，TQ 后到自动修”。不需要跨进程状态机。 |
| TQ 迟到/零成交量如何收盘可见 | tick final 收盘即落盘（provisional）→ 前端立即可见；TQ 零量 final 到达后同 ts 覆盖 tick（现有 `overwrite_sources={'tick'}`）并写 dirty。tick 也不足/无成交时保持 gap，不伪造。 |
| CTP 末根 | 复用 `CtpMinuteAggregator.flush_due` + `CtpSymbolBarAggregator`，由 `md_gateway` 段末闭合、发 `md.bar.ctp.*`，canonical 仍由 tq_stream arbiter 单写者落盘。**不加 CTP finalizer**：CTP 无历史 K 线回补能力，finalizer 无物可补。 |

**TQ 目标架构（单写者 + 两种来源）**：`tq_stream` 唯一 canonical 写者；tick 末根走 `persist_tick_bar`（provisional），TQ final 走 `append_canonical_bars`（覆盖 tick）。TQ 迟到时优先依赖 tq_stream 已订阅 kl 的自然落盘（`_collect_persist_rows` 的 closed/force 路径）；若 S-0 实测证明 TQ 不向已订阅连接补发，则仅增加“限频补拉”纯函数，由 maintenance 两窗口或 tq_stream 低频看门狗调用，**不恢复常驻容器/状态机**。

**CTP 目标架构（不新增写者）**：段末 `flush_due` 闭合当前桶；`_close` 的 coverage/first_tick/gap 守卫决定 final/partial；断线/重启 `reset()` 丢弃未闭合桶，不 flush 残缺；零 tick 无桶、不产 final；LIVE 无 CTP final 时按现有 TQ 回退/暂停 OPEN。CTP 独立 canonical 化不在本次。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 |
|---|---|
| INV-S-01 | TQ 1m/派生 canonical 只由 `tq_stream` 写；不得新增第二常驻写者。tick 只能写 `source=tick` 的 session 末根 1m 及其派生桶。 |
| INV-S-02 | 不覆盖已有 `tq/ctp/tdx` 定稿；只允许定稿覆盖同 ts 的 `source=tick`，且覆盖后写 dirty 重建派生。 |
| INV-S-03 | 不合成/不伪造 TQ/CTP 未给的 bar；零成交量只接受 TQ 原始 `volume=0`，tick 路径仍拒绝 `volume=0`。 |
| INV-S-04 | repair 遇到末根缺失只 deferred、不 build、不清 dirty、不计失败；dirty 保留到 TQ 到齐或人工处理。同一 symbol 的缺口日志 30 分钟内最多一条。 |
| INV-S-05 | 删除 CF 后不得改变读端：`load_bars` 默认过滤 provisional；REST 保留 `source/provisional`；策略/回测不消费 tick。 |
| INV-S-06 | 补拉（若启用）只写目标单根、只补缺失、不整段重拉；TQ 目标 ts 不匹配/OHLC 非法/合约不可判定时 fail-closed 不写。 |
| INV-S-07 | CTP 末根只在真实 tick 覆盖足且段末闭合时 final；断线/重启/零 tick 不产出伪 final；不写 canonical/Parquet（仍走 arbiter 单写者）。 |
| INV-S-08 | 删层不改任何已落盘数据；回滚只恢复代码/compose，无 DB migration、无数据迁移。 |

## 3. 删除 / 合并 / 保留清单

| 对象 | 处置 | 说明 |
|---|---|---|
| `processes/close_finalizer.py` 常驻进程 | **删除**（`fetch_target_bar/finalize_target` 若保留则抽为纯函数迁到维护/CLI） | 不新增容器；删除 compose `close_finalizer` 服务及 TQ 凭证注入。 |
| `processes/close_final_pending.py` + Redis `md:close_final:*` | **删除** | 不再需要 pending/real_gap/expired、退避、deadline、跨周末。 |
| `repair_worker` pending 读取/抑制/NO_SOURCE pending 清理 | **删除 pending 部分**；NO_SOURCE dirty 清理可保留（独立合理） | 改为 deferred + 日志去重。 |
| T1 tick final（`tick_final.py`/`bar_persist.py`） | **保留** | 收盘即见与重启可见的唯一手段；不改语义。 |
| `parquet_store` per-file flock | **保留** | 通用并发加固；保留测试。 |
| TQ 迟到补根 | **降级为可选** | S-0 实测后决定：自然落盘已覆盖 → 全删；不覆盖 → maintenance 16:30 与收盘后短窗口或 tq_stream 限频看门狗。 |
| CTP `flush_due`/`CtpSymbolBarAggregator` | **保留** | 不新增 finalizer；补断线/零 tick 单测与文档。 |
| maintenance 末根门禁 | **保留** | 只做报告/fail-closed，不承担每 session 补根。 |
| 前端 tick 徽标/provisional | **保留** | 不改前端。 |

## 4. 批次矩阵（每批可独立验收/独立会话）

统一硬约束：实现前 1 页设计 → 只改本批 → 受影响 T0/T1 + 批次门禁一次 → reviewer 只审本批 diff → 最多 2 轮修复。

| Wave | 范围 | 依赖 | 必须守住 | 交付物 | 验收 |
|---|---|---|---|---|---|
| **S-0 观测（今晚夜盘/明日日盘，不改代码）** | 停 `close_finalizer` 容器；观察 TQ 迟到根是否进入 tq_stream 已订阅 kl 并落盘（23:00/01:00/02:30/11:30/15:00/15:15） | 无 | INV-S-01/03 | 观测记录（日志/Parquet 尾行/时间戳） | W-S-01 |
| **S-1 删层（下一交易时段休市，约 1–2h）** | 删 `close_finalizer`/`close_final_pending`/compose 服务/repair pending 抑制/相关测试；保留 flock/T1；更新 backend.md 子系统地图 | S-0 | INV-S-01/02/04/05/08 | diff、T0/T1 日志、回滚补丁 | W-S-02/03/04/07 |
| **S-2 可选兜底（S-0 证明“不自然落盘”才做）** | `finalize_target` 接入 maintenance 16:30 与收盘后短窗口或 tq_stream 限频看门狗；只补缺失末根 | S-0/S-1 | INV-S-03/06 | diff、单测、手动目标补根证据 | W-S-05 |
| **S-3 CTP 收口（文档+单测，不改生产）** | 明确 flush_due/断线 reset/零 tick 语义；补单测；文档写“CTP 不加 finalizer” | 无 | INV-S-07 | 文档、单测日志 | W-S-06 |

**今天/下一交易时段可行性**：今天只做 **S-0**（停容器 + 观测，随时可恢复），不动代码；**S-1 在下一交易时段休市窗口执行**（纯删层，可回滚）。不建议今天直接删代码：TQ 推送行为未实测 + 工作区未提交，风险不可控。

## 5. 验收标准（命令在 app 容器 `/workspace`）

| 编号 | 检查 | 命令/操作 | 判定 | 证据 |
|---|---|---|---|---|
| W-S-01 | TQ 迟到是否自然落盘 | 停 `close_finalizer`；到 23:00/01:00/02:30/11:30/15:00 后查 `docker compose logs --since=2h tq_stream` 与 `pd.read_parquet('data/bars/1m/<s>.parquet').tail(2)` | tq_stream 出现迟到 1m final 或 Parquet 末根 `source=tq`；记录未补品种/ts 作为 S-2 触发 | 日志 + Parquet 输出 |
| W-S-02 | 容器删除 | `docker compose -f .devcontainer/docker-compose.devcontainer.yml config --services`；`docker compose up -d --remove-orphans` | 服务列表无 `close_finalizer`；无残留容器 | 命令输出 |
| W-S-03 | 删层后回归 | `bash scripts/agent/test.sh pytest tests/processes/test_repair_worker.py tests/infrastructure/test_parquet_store.py -q`；`python3 scripts/quality/domain_registry.py check` | 全绿；无未映射/跨域 | 日志 |
| W-S-04 | repair 缺数据行为 | 注入/保留一个缺末根 dirty，跑一轮 repair；再等 TQ 补根 | 首轮 `deferred>0`、不 build、不清；日志 ≤1 条/30min；补根后 dirty 清 | 日志 + Redis |
| W-S-05 | 可选补拉 | 若启用：`--once --symbols wr --target-ts <session末根>` | 只新增/覆盖目标单行；不覆盖定稿；无其他 ts 变化 | 前后行数/值 |
| W-S-06 | CTP 末根边界 | `bash scripts/agent/test.sh pytest tests/...ctp... -q`（按实际路径） | flush_due 段末闭合；断线 reset 不落盘；零 tick 无 final | 单测日志 |
| W-S-07 | 回滚安全 | 恢复 compose/文件后 `docker compose up -d`；对比 Parquet 校验和 | tq_stream 正常；删层期间无数据变化 | diff/校验和 |

## 6. 失败路径（fail-closed）

| 场景 | 行为 | 可观测 |
|---|---|---|
| TQ 迟迟不给末根 | 不写盘；tick provisional 可见；repair deferred；不刷屏 | gap/dirty + 30min 日志 |
| TQ 给零成交量末根 | 接受 `source=tq, volume=0`；不合成 | 行值 + 审计 |
| TQ 迟到根不进入已订阅连接 | S-0 记录；S-2 才启用补拉；未启用则告警/人工 | W-S-01 记录 |
| repair 在缺数据时 build | 禁止（INV-S-04）；只 deferred | 单测 |
| 补拉目标 ts 不匹配/OHLC 非法/合约不可判定 | 拒绝写入，不猜 | 错误日志 |
| CTP 断线/重启 | `reset()` 丢弃未闭合桶；不 flush 残缺 | 单测/日志 |
| CTP 零 tick | 无桶、无 final；不伪造 | 单测/日志 |
| 删除后回滚 | 恢复文件/compose；无数据迁移 | W-S-07 |

## 7. 非目标

- 不改 TQ/CTP 选源/优先级/仲裁；不新增 DB migration；不做全库重拉。
- 不修 TQ“预 final 与最终值不一致”的覆盖问题（已有 tq 行仍 skip）。
- 不做 CTP 独立 canonical 写者/finalizer；不改策略/回测消费口径；不改前端。
- 不把 tick provisional 交给策略/回测。

## 8. 风险与待用户裁决

1. **关键实验**：TQ 迟到根是否推送到已订阅的 tq_stream？推 → 可全删 CF；不推 → 必须保留 S-2 的极简补拉。建议先 S-0，再决定 S-1/S-2。
2. **删 CF 后 TQ 永不达**：只能告警/人工 backfill；是否接受“少数品种末根长期缺失、不自动重试”。
3. **repair 日志去重**：进程内 tracker 重启后从零计时；是否接受（推荐接受，避免再引入 Redis 状态）。
4. **维护补拉窗口**：16:30 只覆盖日盘；夜盘末根需收盘后短窗口或 tq_stream 看门狗。
5. **锁保留**：建议保留；若要求“最小 diff”，也可只保留 flock 代码不扩范围。
6. **工作区未提交**：删除前必须由主 agent 建 stash/补丁快照；不得无备份 `rm`；设计页不授权 commit。
