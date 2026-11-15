/** E2E：回测工作台（容器侧 Playwright）。
 *
 *  创建一条内置日线回测 → 验证列表/报告/权益/K 线/交易明细 → 导出与参数扫描弹窗。
 *  临时 E2E 账号由 `scripts/test/run_e2e.sh` 播种，结束时 seed_e2e_user.py 清理其回测任务。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;

async function createRun(page: Page): Promise<string> {
  const resp = await page.request.post("/api/backtest/jobs", {
    data: {
      symbols: ["rb"],
      interval: "day",
      initial_capital: "1000000",
      strategy_id: null,
      strategy_version: null,
    },
  });
  expect(resp.ok()).toBeTruthy();
  const runId = (await resp.json()).run_id as string;
  expect(runId).toMatch(/^bt-/);
  await expect
    .poll(
      async () => {
        const statusResp = await page.request.get(`/api/backtest/runs/${runId}`);
        return statusResp.ok() ? (await statusResp.json()).status : "HTTP_ERROR";
      },
      { timeout: 60_000, intervals: [500, 1000, 2000] },
    )
    .toBe("SUCCEEDED");
  return runId;
}

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

test("回测：创建 → 列表/报告/权益/K 线 → 对比/导出/参数扫描", async ({ page }) => {
  test.setTimeout(90_000);
  await login(page);

  const runId = await createRun(page);
  const secondRunId = await createRun(page);

  await page.goto("/backtest");
  await expect(page.getByRole("heading", { name: "回测", exact: true })).toBeVisible();
  const item = page.locator(".run-item").filter({ hasText: runId });
  const secondItem = page.locator(".run-item").filter({ hasText: secondRunId });
  await expect(item).toBeVisible();
  await expect(secondItem).toBeVisible();
  await item.click();

  await expect(page.getByText("权益曲线", { exact: true })).toBeVisible();
  await expect(page.getByText("交易明细", { exact: true })).toBeVisible();
  await expect(page.locator(".metric")).toHaveCount(6);
  await expect(page.locator(".trade-row").first()).toBeVisible();
  await expect(page.locator("canvas").first()).toBeVisible();

  await item.getByRole("checkbox").click();
  await secondItem.getByRole("checkbox").click();
  await page.getByRole("button", { name: "对比 2" }).click();
  await expect(page.getByRole("heading", { name: "回测对比", exact: true })).toBeVisible();
  await expect(page.locator(".compare-row").filter({ hasText: "总收益" })).toBeVisible();
  await page.keyboard.press("Escape");

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 JSON" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe(`${runId}.json`);

  await page.getByRole("button", { name: "参数扫描" }).click();
  const scanModal = page.getByTestId("backtest-scan-modal");
  await expect(scanModal.getByRole("heading", { name: "参数扫描（内置策略）", exact: true })).toBeVisible();
  // B6.5 结构化表单：品种分组多选 + 参数数字表单 + 网格行 + 可选日期，不再有 JSON textarea。
  await expect(scanModal.locator("textarea")).toHaveCount(0);
  await expect(scanModal.getByTestId("backtest-scan-instruments")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-param-fast_window")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-grid-row")).toHaveCount(1);
  // 执行周期不参与扫描，弹窗不得再出现该控件。
  await expect(scanModal.getByTestId("backtest-scan-execution-interval")).toHaveCount(0);
  await expect(scanModal).toContainText("已选 1 个");
  // 网格收敛为 1 组（默认 5,10,20），缩短同步扫描时间；日期留空 = 全部历史。
  await scanModal.getByTestId("backtest-scan-grid-values-0").locator("input").fill("5");
  await scanModal.getByRole("button", { name: "开始扫描" }).click();
  await expect(scanModal.locator(".scan-row").nth(1)).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "关闭" }).click();

  await page.getByRole("button", { name: "新建回测" }).click();
  await expect(page.getByRole("heading", { name: "新建回测", exact: true })).toBeVisible();
  // R-24/R-22：回测新建只使用用户策略，默认选中本人默认副本；不再提供内置趋势策略入口。
  const strategySelect = page.getByTestId("backtest-strategy-select");
  await expect(strategySelect).toBeVisible();
  await expect(strategySelect).not.toContainText("内置趋势策略（TREND_ATR）");
  await expect(page.getByTestId("backtest-no-strategy")).toHaveCount(0);
  await expect(page.getByTestId("backtest-version-select")).toBeVisible();
  await page.getByRole("button", { name: "取消" }).last().click();
});
