# scripts/quality/：质量 Ratchet 入口（G-01）

设计基线见 `docs/agents/quality-baseline.md`。本目录只做**检查与基线维护**，
不改业务代码；所有检查在工具/基线缺失时 **fail-closed**（非 0，不静默跳过）。

## 命令

```bash
# 后端：体量 + 指标 + import-linter 分层契约 + vulture 死代码
bash scripts/quality/ratchet.sh backend

# 只检查暂存区（pre-commit 用）
bash scripts/quality/ratchet.sh backend --staged

# 前端：体量 + 指标（前端 lint/knip/madge 不在 G-01-B 后端批次）
bash scripts/quality/ratchet.sh frontend

# 全量：backend + frontend
bash scripts/quality/ratchet.sh all

# check 是 all 的别名（CI 入口）；可配 --base 指定比较基线
bash scripts/quality/ratchet.sh check --base origin/dev

# 校验基线是否与当前树一致（只读）
bash scripts/quality/ratchet.sh baseline

# 生成/收紧基线：存量只减不增，必须带原因
bash scripts/quality/ratchet.sh baseline --update --reason "G-01-B 初始基线"

# 解释单个指标/文件
bash scripts/quality/ratchet.sh explain backend_src_noqa
bash scripts/quality/ratchet.sh explain backend/src/futures_trading/processes/trade_gateway.py
```

## 体量阈值（已确认）

| 类别 | 新增文件 warn | 新增文件 fail | 被改净增 | 存量冻结 |
|---|---|---|---|---|
| Python 业务 `backend/src/**` | 600 | 800 | +100 | >=3000 净增 <=0 |
| Python 测试 `backend/tests/**` | — | 800 | +100 | >=3000 净增 <=0 |
| Vue `frontend/src/**/*.vue` | 500 | 800 | +80 | >=3000 净增 <=0 |
| TS `frontend/src/**/*.ts` | 500 | 800 | +80 | >=3000 净增 <=0 |

- 迁移、`*.d.ts`、生成文件不适用；禁止把业务代码挪到 `tests/` 规避体量规则。
- 被改文件若当前 <3000，改动后不得 >=3000；存量 >=3000 文件进入
  `baseline/file_size.json.frozen`，只能缩小/拆出，不能增长。
- `baseline/file_size.json.warn` 是存量预警清单（后端 >=1500、前端 >=1200），
  只做可观测，不参与失败判定。

## 指标（baseline/metrics.json）

| 指标 | 说明 |
|---|---|
| `backend_src_noqa` / `backend_tests_noqa` | 含 `noqa` 的行数 |
| `backend_src_type_ignore` / `backend_tests_type_ignore` | 含 `type: ignore` 的行数 |
| `frontend_bare_fetch` | 裸 `fetch(` 行数（排除 `api/client.ts`） |
| `frontend_dup_req` | 重复定义 `async function req` 的文件数 |

所有指标**只减不增**。下降后用 `baseline --update --reason <原因>` 收紧；
上升直接失败。

## 依赖方向（backend/.importlinter）

- `domain` 不得依赖 `application` / `infrastructure` / `router` / `processes`；
- `application` 不得依赖 `router` / `processes`；
- `infrastructure` 不得依赖 `application`。

存量 **22 处** `infrastructure -> application` 已在 `backend/.importlinter`
的 `ignore_imports` 登记（G-01-B 登记 6 处 + G-01-C 实测补登 16 处：`application.dtos`、
`account_environment`、回测编排 `roll/signal_pipeline/strategy/builtin_semantics`、
CTP `account_service/ports/ctp_subscription_registry`），**只减不增**；G-01-C 不伪造修复。
移除条件：G-01-E 把 `Bar/Tick/account_environment` 等 DTO/契约下沉 `common/`，并拆解
回测/CTP 对 application 编排的直连后，逐行删除对应条目。

## vulture

- 配置在 `backend/pyproject.toml` 的 `[tool.vulture]`（`min_confidence = 80`）；
- 框架/协议隐式使用的符号登记在 `backend/vulture_whitelist.py`；
- 白名单**不得**用于隐藏业务死代码。

## 当前基线状态（2026-12-06，commit 5066580）

- `file_size.json`：后端 6 个 >=3000 文件冻结（`trade_gateway.py` 6699、
  `strategy_live_runtime.py` 5991、`strategy_service.py` 4182、`router/trading.py` 3213，
  以及测试 `test_trade_gateway.py` 6986、`test_strategy_live_runtime.py` 3055）；
  后端 19 个 1500–3000（含测试）、前端 11 个 >=1200 进入预警清单。
- `metrics.json`：`noqa` 存量 1222 行（src 434 + tests 788）、
  `type: ignore` 366 行（src 103 + tests 263）、裸 fetch 7、重复 req 13。
- Ruff 新增 `RUF100, PGH003, PGH004`：
  - `PGH003` / `PGH004` 当前 0 命中（存量 `type: ignore` / `noqa` 均带规则码）；
  - `RUF100` 若直接全量检查会报 1222 条，因为大量 `noqa` 是给**尚未启用**的
    规则族（BLE/SLF/ANN/PLC/PLR/PLW/TCH/S102）预留的。G-01-B 已把上述规则族
    加入 `[tool.ruff.lint].external` 作为存量冻结，剩余真实 unused-noqa
    为 **30 条**（E402 21、E501 3、UP041 2、TCH002/B018/ARG001/ARG002 各 1；
    不删存量，留 G-01-C 清理）。
- `vulture` / `import-linter` 已加入 `backend` dev 组；本机尚未安装、镜像未重建时
  `ratchet.sh backend` 会 fail-closed。按 `AGENTS.md #2` 重建 10 服务共用镜像后，
  用 `docker exec` 或容器内命令复核。

## 非目标

- 不实现前端 ESLint/knip/madge/jscpd（G-01-C/D 或前端批次）；
- 不自动修改业务代码、不自动删除 `noqa`；
- 不把基线当“通过”的默认值：基线缺失/损坏一律失败。
