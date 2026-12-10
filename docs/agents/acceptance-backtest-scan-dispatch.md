# 设计页：参数扫描投递 backtest_worker（acceptance-backtest-scan-dispatch）

> 状态：待主 agent / 用户确认后派发实现；闭环后由 product 沉淀永久教训并删除本文件（git 历史保留）。
> 批次编号：Wave SCAN-A；验收编号：W-SCAN-xx。

## 1. 背景与目标

一句话：把 `POST /api/backtest/scan` 从「API 进程内 bwrap 执行」改为「API 只投递、由具备 bwrap 能力的 backtest_worker 执行」，保持同步 HTTP 响应契约不变，使生产/E2E 在 api_dashboard 无 SYS_ADMIN/seccomp 的情况下扫描仍可用。

事实基线（ops 已复现）：扫描当前在 api_dashboard 内 `asyncio.to_thread(run_sandboxed_scan, …)` → spawn bwrap；生产/E2E 的 api_dashboard 刻意无 SYS_ADMIN，扫描失败；`backtest_worker`（及 `backtest_worker_e2e`）已有 SYS_ADMIN/seccomp=unconfined 并负责 CODE 回测沙箱。

## 2. 不变量（逐条可检验）

| 编号 | 不变量 | 检验方式 |
|---|---|---|
| INV-SCAN-01 | API 进程不执行用户代码：router 不 import/调用 `run_sandboxed_scan`、`build_sandbox_command`、`subprocess` | `rg "run_sandboxed_scan\|build_sandbox_command\|subprocess" backend/src/futures_trading/trading/router/backtest.py` 无命中；单测断言 scan 路径未调用沙箱构造函数 |
| INV-SCAN-02 | 扫描只在具备 bwrap 的进程执行：仅 `backtest_worker` 消费扫描队列并 spawn 沙箱 | worker 单测覆盖消费路径；E2E 中 `api_dashboard_e2e` 无 cap 仍扫描成功 |
| INV-SCAN-03 | 请求/响应有界，超时 fail-closed：单请求/响应字节上限、队列长度上限、API 等待总超时、worker 执行总超时 | 协议/客户端单测：超限 → 413、队列满 → 429、等待超时 → 504、执行超时 → 504；均不返回空结果 |
| INV-SCAN-04 | 无 DB/Redis/CTP 凭证进入沙箱：子进程沿用 `build_sandbox_command`（clearenv + 只读挂载 + 无网络），协议只承载 `raw + cost_snapshot` | 复用现有沙箱 env 断言测试；协议字段白名单单测（不含 DATABASE_URL/CTP_*/REDIS_URL） |
| INV-SCAN-05 | 单 worker 不阻塞正常回测过久：扫描为独立 task + `asyncio.to_thread`；回测优先；回测与扫描共享沙箱执行槽（容量 1）；回测被扫描延迟上界 = `backtest_scan_exec_timeout_seconds` | worker 单测：扫描执行中回测仍能 BRPOP；回测队列非空时扫描不抢槽；延迟断言 ≤ 配置超时 |
| INV-SCAN-06 | 响应与现有 `ScanResponse` 兼容：`strategy_id/strategy_version/signal_intervals/execution_interval/grid/candidate_count/evaluated_count/partial/results/failures` 字段与排序键不变 | router 单测断言返回结构与 `build_scan_response` 一致；`backtest.spec.ts` 结果行断言不变 |
| INV-SCAN-07 | 协议唯一真源：`schema_version` 必须匹配，请求/响应结构/大小校验集中在纯协议模块，API 与 worker 共用 | 协议单测（版本不匹配/非对象/超长） |
| INV-SCAN-08 | 失败不静默（fail-closed）：未启动/心跳缺失→503；队列满→429；等待超时→504；协议损坏→503；沙箱不可用→503；全部候选失败→422 且带 failures | 客户端/worker 故障注入单测逐条断言 HTTP 码与 `{code,message,context}` |
| INV-SCAN-09 | 无新增跨域/向上依赖：协议在 `platform/`（纯标准库）；client 在 `infrastructure/backtest/`；application 薄编排；router 只调 application；域登记/边界/lint 全绿 | `domain_registry.py check`、`module_boundaries.py check`、`lint-imports`、`ratchet.sh backend` |
| INV-SCAN-10 | 无 DB 写入、无重试补偿：扫描不创建 `backtest_runs`；`request_id` 唯一，重复消费覆盖同一响应；失败由用户重试 | worker 单测断言无 PG 调用；git diff 无 models/migration 变更 |

## 3. 影响面与改动顺序

| 顺序 | 文件（新增/改） | 内容 |
|---|---|---|
| 1 | 新增 `backend/src/futures_trading/platform/backtest_scan_protocol.py` | 纯协议：`schema_version`、key 命名 `{prefix}:backtest:scan:{jobs,req,resp}`、TTL、大小/队列上限、`ScanJobRequest`/`ScanJobResponse` 编解码与结构校验 |
| 2 | 新增 `backend/src/futures_trading/trading/infrastructure/backtest/scan_client.py` | Redis 投递/心跳预检/队列满检查/轮询等待/清理；异常类型 `ScanUnavailable/ScanBusy/ScanTimeout/ScanTooLarge/ScanProtocol` |
| 3 | 新增 `backend/src/futures_trading/trading/application/strategy/backtest/scan_dispatch.py` | 薄编排：组装请求、调用注入 client（默认 infrastructure 实现，测试可注入 fake）、错误码 → HTTP 映射（仿 `dry_run/gate.py`） |
| 4 | 改 `backend/src/futures_trading/trading/application/strategy/backtest/scan.py` | 保留 `normalize_scan`/`prepare_scan`/`execute_scan`/`build_scan_response`/`run_sandboxed_scan`（后者仅供 worker）；新增可选 deadline/cancel 钩子供 worker 执行超时使用（细节归实现角色） |
| 5 | 改 `backend/src/futures_trading/trading/router/backtest.py` | `create_scan` 改为调 `scan_dispatch.submit_scan`；删除 `asyncio.to_thread(run_sandboxed_scan)` 与相关 import；预检顺序（结构→成本模型→投递）保持不变 |
| 6 | 改 `backend/src/futures_trading/processes/backtest_worker.py` | 新增扫描消费 task：BRPOP 扫描队列 → 取请求 → 等沙箱槽（回测优先）→ `asyncio.to_thread(run_sandboxed_scan)` → 写响应；启动/停止/超时/异常处理 |
| 7 | 改 `backend/src/futures_trading/common/settings.py` | 新增 `backtest_scan_*`（redis 不新增凭证，复用 `REDIS_URL`；TTL/大小/队列/超时/轮询/优雅退出预算） |
| 8 | 改 `.devcontainer/docker-compose.devcontainer.yml` | 仅按需注入 scan 环境变量；**api_dashboard/api_dashboard_e2e 不加任何 cap**；`backtest_worker(_e2e)` 能力保持不变 |
| 9 | 改测试 + 确认 E2E | 见 §5 矩阵；`frontend/tests/e2e/backtest.spec.ts` 不改（真实路径），`backtest_multitimeframe_scan.spec.ts` 为页面 mock 不受影响 |

不新增 application 跨域 import；扫描队列与回测同域（strategy/backtest），无 `.module-boundaries.toml` 新增域。

## 4. 失败路径（每步显式，fail-closed）

| 场景 | 行为 | 对外 |
|---|---|---|
| 扫描 Redis 不可用（投递/等待） | 不投递或中止等待，立即失败 | 503 `SCAN_UNAVAILABLE` |
| `backtest_worker` 未启动/心跳缺失（`{prefix}:proc:backtest_worker:hb` 不存在） | 不投递（与 dry-run 同构） | 503 `SCAN_UNAVAILABLE` |
| 扫描队列长度 ≥ 上限 | 短暂等待后仍满即拒绝 | 429 `SCAN_BUSY` |
| 请求超过字节上限 | 不投递 | 413 `SCAN_TOO_LARGE` |
| API 等待超过 `wait_timeout` | 删除请求 key（避免迟到执行），fail-closed | 504 `SCAN_TIMEOUT`；等待期间心跳消失 → 503 |
| worker 执行超过 `exec_timeout` | 父进程读取循环检查 deadline → terminate 沙箱子进程 → 写错误响应 | 503/504 `SCAN_EXEC_TIMEOUT`（映射见下） |
| 沙箱不可用（bwrap 缺失/无权限） | worker 捕获 `SandboxUnavailable` 写错误响应 | 503 `SCAN_UNAVAILABLE` |
| 响应缺失/畸形/版本不符/`request_id` 不一致 | API 视为协议失败，不返回空结果 | 503 `SCAN_PROTOCOL_INVALID` |
| worker 执行异常（用户代码/全部候选失败） | worker 写结构化错误；全部候选失败保留 failures | 422 `SCAN_ALL_CANDIDATES_FAILED`（含 `failures`） |
| 客户端断开/请求取消（asyncio 取消） | API 清理请求 key，不再等待；worker 若已取走则跑完写响应，TTL 回收 | 连接已断，无响应 |
| worker 优雅退出（SIGTERM） | 停止领取新扫描；置 stop 标志使当前沙箱 terminate；已有响应保留 TTL | 在途请求按超时/503 |
| Redis 重启/flush | 队列/请求/响应 key 丢失；worker BRPOP 异常不退出（沿用现有模式） | API 等待期 Redis 异常 → 503；响应丢失 → 504 |
| 重复投递/重复消费 | `request_id` 幂等键；覆盖同一响应，不写 DB | 结果确定，无副作用 |

## 5. 批次划分（建议 1 批）

### Wave SCAN-A（单批，可独立验收、可独立开会话）

| 步骤 | 范围 | 依赖 |
|---|---|---|
| A1 | 协议模块 + 协议单测 | 无 |
| A2 | infrastructure client + fake Redis 单测（心跳/队列/超时/大小/协议/清理） | A1 |
| A3 | application `scan_dispatch` + 错误映射单测 | A1/A2 |
| A4 | router 切换（删除沙箱调用）+ router 单测改 mock `submit_scan` | A3 |
| A5 | worker 扫描消费（沙箱槽、回测优先、超时、关闭）+ worker 单测 | A1/A4 |
| A6 | settings + compose 注入（不改 API cap）+ 质量门禁 | A5 |
| A7 | E2E 回归（隔离 lane） | A6 |

必须守住的不变量：INV-SCAN-01/02/03/05/06/08/09。

每批硬约束流程：
1. 实现前 1 页设计（即本页 §3/§4 展开到文件级）；
2. 只改本批范围（A1–A7 全部属本批，仍不得顺手改前端/回测任务路径）；
3. 受影响测试 + 回归一次（T0 单文件 → T1 受影响子集 → 提交前 T2 一次）；
4. reviewer 只审本批 diff；
5. 最多 2 轮修复。

每批交付物：协议/客户端/编排/worker 代码与单测；`backtest.spec.ts` 隔离 lane 通过证据；质量门禁输出；compose 无 API cap 的断言输出。

### 测试矩阵

| 层级 | 用例 | 命令/位置 |
|---|---|---|
| T0 | 协议编解码/版本/大小 | 新增 `backend/tests/platform/test_backtest_scan_protocol.py` |
| T0 | client 心跳/队列/超时/协议/清理（fake Redis） | 新增 `backend/tests/infrastructure/test_backtest_scan_client.py` |
| T0 | dispatch 错误映射 | 新增 `backend/tests/application/test_backtest_scan_dispatch.py` |
| T0 | router 只投递不执行沙箱 | 改 `backend/tests/processes/test_backtest_router.py::TestScanStrategyDispatch`（mock `submit_scan`） |
| T0 | worker 消费/回测优先/执行超时/关闭/无 DB | 新增 `backend/tests/processes/test_backtest_worker_scan.py` |
| T1 | scan 预检不回归 | `backend/tests/application/test_scan.py` |
| T1 | 质量门禁 | `python3 scripts/quality/domain_registry.py check`、`module_boundaries.py check`、`cd backend && PYTHONPATH=src lint-imports`、`bash scripts/quality/ratchet.sh backend` |
| T2 | 隔离 E2E | `bash scripts/test/run_e2e.sh tests/e2e/backtest.spec.ts` |

## 6. 验收标准（可执行）

| 编号 | 验收项 | 命令 / 路径 | 判定 |
|---|---|---|---|
| W-SCAN-01 | API 不 import 沙箱执行 | `rg -n "run_sandboxed_scan\|build_sandbox_command\|subprocess" backend/src/futures_trading/trading/router/backtest.py` | 无命中（退出码 1） |
| W-SCAN-02 | 域/边界/分层/体量门禁 | 见 §5 T1 四条命令 | 全部退出码 0 |
| W-SCAN-03 | 单测全绿 | `bash scripts/agent/test.sh pytest backend/tests/platform/test_backtest_scan_protocol.py backend/tests/infrastructure/test_backtest_scan_client.py backend/tests/application/test_backtest_scan_dispatch.py backend/tests/processes/test_backtest_worker_scan.py backend/tests/processes/test_backtest_router.py backend/tests/application/test_scan.py` | `0 failed, 0 error` |
| W-SCAN-04 | API 无 cap 仍能扫描（真实链路） | `bash scripts/test/run_e2e.sh tests/e2e/backtest.spec.ts` | 扫描结果行出现、用例 PASS |
| W-SCAN-05 | api_dashboard 仍无 cap | `docker compose --profile e2e --env-file .devcontainer/.env -f .devcontainer/docker-compose.devcontainer.yml config --format json \| python3 -c "import json,sys; s=json.load(sys.stdin)['services']; assert not s['api_dashboard'].get('cap_add'); assert not s['api_dashboard_e2e'].get('cap_add')"` | 退出码 0 |
| W-SCAN-06 | backtest_worker 具备 bwrap 能力 | `docker compose --profile e2e --env-file .devcontainer/.env -f .devcontainer/docker-compose.devcontainer.yml exec -T backtest_worker_e2e bwrap --unshare-all --ro-bind /usr /usr --dev /dev true` | 退出码 0 |
| W-SCAN-07 | 心跳缺失 → 503 | `pytest -k "scan_worker_heartbeat_missing"` | 断言 503 + `SCAN_UNAVAILABLE` |
| W-SCAN-08 | 队列满 → 429 | `pytest -k "scan_queue_full"` | 断言 429 + `SCAN_BUSY` |
| W-SCAN-09 | 等待/执行超时 → 504 | `pytest -k "scan_wait_timeout or scan_exec_timeout"` | 断言 504 |
| W-SCAN-10 | 协议损坏/版本不符 → 503 | `pytest -k "scan_protocol"` | 断言 503，不返回空结果 |
| W-SCAN-11 | 沙箱/全部候选失败映射 | `pytest -k "scan_sandbox_unavailable or scan_all_failed"` | 503 / 422（422 携带 failures） |
| W-SCAN-12 | 回测不被阻塞超过上界 | `pytest -k "scan_yields_to_backtest"` | 断言回测延迟 ≤ 配置超时；扫描等待期间回测仍可 BRPOP |
| W-SCAN-13 | 响应兼容 | `pytest -k "scan_response_contract"`；E2E W-SCAN-04 | 字段/排序/partial/evaluated_count/failures 与现状一致 |

生产环境真实验收（真实栈扫描 200 + 结果行）需可访问生产栈，若本轮不可得记 BLOCKED/EXEMPT，不判代码失败；W-SCAN-04/05/06 在隔离栈即为门禁证据。

## 7. 非目标

- 不改前端扫描 UI、不改同步 HTTP 契约、不新增轮询/任务化扫描。
- 不实现 IR 扫描（仍 422 `SCAN_IR_UNSUPPORTED`）。
- 不给 api_dashboard / api_dashboard_e2e 增加任何 cap 或 seccomp 放宽。
- 不用同步 HTTP 长连接在 API 进程直接执行用户代码。
- 不为扫描新建 DB 任务记录/队列持久化/自动重试补偿（失败即用户重试）。
- 不重构 `run_sandboxed_scan` 的沙箱语义、不调整回测任务的沙箱执行路径。
- 不新增扫描专用 Redis ACL 用户（复用现有 `REDIS_URL`；如后续收紧另立设计）。

## 8. 待确认问题（需主 agent/用户裁决）

1. 扫描与回测共享 `backtest_worker`（本页默认，回测优先 + 有界延迟）是否接受；还是新增独立 `backtest_scan_worker` 进程（更强隔离，但需改 compose/服务数与 cap 面）。
2. `backtest_scan_wait_timeout_seconds` / `exec_timeout_seconds` 默认值：本页建议 330s / 300s；E2E 目前 3 候选 day 数据，`backtest.spec.ts` 结果等待 30s，是否需压到更小默认值。
3. worker 优雅退出时在途扫描：本页选择「终止并尽量写错误响应；写不出则 TTL 丢弃」，是否改为「等待完成（受 stop_grace_period 限制）」。
4. 是否本轮就把 `run_sandboxed_scan` 从 `scan.py` 移到 infrastructure/worker 专用模块（最小改动方案保留在原处，仅加 router 禁 import 门禁）。
5. 扫描队列/响应是否需要独立 Redis ACL 用户（当前复用默认用户，API 本来即持全权）。
