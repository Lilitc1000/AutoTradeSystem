/** 真实浏览器（真实后端，不 mock）验证 IR 规则页与实例状态面板。
 *
 * 数据来源：`scripts/seed/seed_e2e_strategy_ir.py` 播种的固定夹具（owner 为独立
 * `e2e_ir_owner`）：策略 `e2e-ir-detail` + RUNNING/SIM 实例 `e2e-ir-detail-1`。
 * spec 以 E2E 管理员身份访问固定策略；由 `bash scripts/test/run_e2e.sh` 负责播种与
 * 清理；本 spec 只读页面，不创建/删除数据。
 */
import { expect, test } from "@playwright/test";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const STRATEGY_ID = "e2e-ir-detail";
const SHOT_DIR = resolveShotDir(process.env.STRATEGY_IR_SHOT_DIR, "strategy-ir-detail");

test("IR 规则页展示条件/状态机/next_open", async ({ page }) => {
  await login(page);

  await page.goto(`/strategies/${STRATEGY_ID}`);
  await expect(page.getByTestId("strategy-kind")).toContainText("IR");
  const rules = page.getByTestId("strategy-rules");
  await expect(rules).toBeVisible();
  const card = page.getByTestId("rule-card-s1");
  await expect(card).toBeVisible();
  // 规则头：评估周期与执行方式（真实 plan/ir，非 mock）
  await expect(card).toContainText("15m 评估");
  await expect(card).toContainText("3m 下一根开盘");
  await expect(card).toContainText("触发条件");
  await expect(card).toContainText("上穿");
  await expect(card).toContainText("动作");
  await expect(card).toContainText("开多");
  // P-31：规则卡动作与状态机表格同源，不得出现 undefined（真实浏览器回归）。
  await expect(card).toContainText("开多（按风险）");
  await expect(card).not.toContainText("undefined");
  await expect(card).toContainText("状态 × 转移");
  await expect(card).toContainText("next_open");
  await expect(card).toContainText("冷却");
  await expect(rules).toContainText("PLAN v1");
  await page.screenshot({ path: `${SHOT_DIR}/browser-rules-page.png`, fullPage: true });
});

test("实例监控状态面板（RUNNING/SIM/绑定）", async ({ page }) => {
  await login(page);

  await page.goto(`/strategies/${STRATEGY_ID}`);
  await page.locator(".n-tabs-tab").filter({ hasText: "实例监控" }).click();

  // 实例行：环境快照 SIM + 绑定账号（不暴露资金账号）
  await expect(page.getByTestId("instance-env-tag").first()).toContainText("仿真");
  await expect(page.getByTestId("instance-binding").first()).toContainText("绑定");
  // 状态面板真实读取实例状态：RUNNING → 中文“运行中”
  const panel = page.getByTestId("monitor-instance");
  await expect(panel).toBeVisible();
  await expect(panel).toContainText("运行中");
  await expect(page.getByTestId("monitor-stats")).toBeVisible();
  await page.screenshot({ path: `${SHOT_DIR}/browser-instance-panel.png`, fullPage: true });
});
