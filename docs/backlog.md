# 待办与阻塞项

> 用途：记录已验收批次之外的补测、外部阻塞、P2 优化；不写进度流水账（进度在 product.md）。
> 状态：`TODO` / `BLOCKED(原因)` / `EXEMPT(原因)` / `DOING` / `DONE`。
> 更新规则：完成一项补证据路径并改 DONE；外部条件变化时更新触发条件。
>
> **完成处理（由主 agent 执行）**：
> 1. 修复/补测验收通过后，主 agent 将条目置 `DONE` + 证据路径
> 2. 结果性知识归口（走经验沉淀流）：新行为约定 → 角色卡（预警表/子系统地图）；进度影响 → product.md
> 3. **本表是待办队列，不是历史档案**：里程碑清理时，product 将已反映到 product.md/角色卡的
>    DONE 条目移出本表（git 历史保留），防止队列只增不减

## 1. 待补测（真实链路）

| ID | 项 | 状态 | 触发条件 | 下一步/证据 |
|---|---|---|---|---|
| B-001 | W1-06 真实撤单 `202→CANCELLED` | BLOCKED(SimNow 时段) | SimNow 7x24 前置 16:00–次日 09:00；或 331 日盘 13:30–15:00 | 挂单→`POST /api/trading/orders/{id}/cancel`→轮询 CANCELLED；audit `order.cancel.request/result`；`order_diffs=[]`；无活动挂单 |
| B-002 | W3-05 真实探针建仓→系统平仓 | BLOCKED(SimNow 时段) | 同上 | 探针开多 1 手后断开→`broker_positions=1`、local=0→前端/API 平 1 手→柜台归零；审计 `position_source=broker` |
| B-003 | W2-07 手续费真实汇总 | EXEMPT(数据源不可得) | 仿真账号提供结算单/资金流水时 | `CThostFtdcTradeField` 无 Commission；当前只能 `commission_source=missing` 告警 |
| B-004 | M4-F-2 24 小时 SHADOW soak | TODO | 需要连续 24h 稳定环境；此前因 CTP 账本一致性问题暂缓，现不再被该问题阻塞 | `cd backend && PYTHONPATH=src python3 scripts/oneoff/soak_m4f2.py --hours 24 --instances 2`；日志 `/tmp/m4f2_soak.log`；当前无运行进程/日志（尚未启动） |
| B-005 | 最终综合 soak（全链路） | TODO | 代码冻结后；期间不改交易/行情/风控/账户/migration | 覆盖多实例/沙箱、worker 崩溃恢复、网关重启对账、日切/结算、心跳/内存；与 B-004（M4-F-2 SHADOW）区分 |
| B-006 | CFFEX / INE 正式时段复测 | BLOCKED(时段) | CFFEX 09:30–11:30/13:00–15:15；INE 21:00–02:30 | 复测开/平仓；7x24 非交易时段失败不算代码错误 |
| B-007 | 结算单 Excel / 券商专有格式 | BLOCKED(样例) | 拿到真实券商结算单样例后 | CTP 标准文本已支持；专有格式按样例适配 |
| B-008 | 云端权限与配置验证 | BLOCKED(无云服务器) | 有云 VM 后 | 验证 bwrap `SYS_ADMIN+seccomp=unconfined`；单实盘 2C8G 优先 |
| B-009 | TTS 1009 / 测试残留 | DEFERRED(TTS 仅测试) | TTS 不再用于生产；测试环境可复现时 | 平仓 1009 未闭环；残留仓位用 TickTrader/柜台清理；不阻塞主系统 |

## 2. P2 优化（不阻塞主账本）

| ID | 项 | 影响 | 下一步 |
|---|---|---|---|
| P2-01 | admin 多 owner `activeId` 取第一个 `is_active` | admin 可能显示/下单到其他 owner 账号 | 后端补“当前用户激活账号”接口；下单 POST 显式 `account_id` |
| P2-02 | 下单 POST 无 `account_id` 字段 | admin/多账号场景下单账号不可控 | 契约增加 `account_id` 或后端校验归属 |
| P2-03 | 前端请求挂起无客户端超时 | 页面可能长时间 loading | 增加请求超时/取消 |
| P2-04 | B9 拒单 `reject_reason` 为空 | 审计/展示信息不足 | 从 StatusMsg/错误回报补齐 |
| P2-05 | B10 `InsertTime` 与本地差约 6.5 分钟 | 时间核对偏差 | 确认 7x24 虚拟时间口径，必要时记录来源 |
| P2-06 | B11 重启瞬态 `ok=false` | 重启窗口短暂阻断 | 已自动恢复；观察是否需要抑制瞬态告警 |
| P2-07 | B12 重启 CANCELLED 无 audit_log | 审计缺口 | 重启同步置 CANCELLED 时补审计 |
| P2-08 | Balance 缺失回落 Available | 权益口径边界 | 缺失时显式未知，不回落可用资金 |
| P2-09 | 保护单用品种级行情而非合约级 | 跨月价差可能影响触发价 | 评估合约级行情来源，单独设计 |
| P2-10 | `DailyPnl`/`Settlement` NULL 唯一键 | 历史 NULL 行并发重复风险 | 补部分唯一索引（低优先级） |

## 3. UX 摩擦日志（走查/日常使用中的体验问题；提炼后进 ui.md「UX 设计规范」）

> 记录格式：现象用用户原话级描述（不需要术语），"翻译"列由 agent 补（违反的体验原则 + 正确范式）。
> 同类摩擦重复出现 → 提炼为 UX 规范条款（见 baseline-plan.md §5.0.3 知识生命周期）。

| ID | 现象（用户原话级） | 翻译（违反的体验原则 / 正确范式） | 状态 |
|---|---|---|---|
| U-01 | 总览持仓隔十几秒出现刷新图标然后刷新，例行刷新抢注意力、观感跳动 | 例行数据轮询应**静默更新**：不引起布局位移、不抢焦点，新鲜度用"最后更新时间"表达；持仓页的「来源标签 + 对账时间」已是正确范式，总览页未沿用 | TODO |

## 4. 完成标准

- 补测项：对应验收标准 PASS + 证据路径写入本表 + product.md 当前阶段更新。
- P2：有明确修复/接受结论；接受则写原因，不再反复讨论。
