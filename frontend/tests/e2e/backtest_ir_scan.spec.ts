/** 真实 IR 参数扫描 E2E（真实浏览器 + 真实后端，不 mock 业务 API）。
 *
 *  数据来源：`scripts/test/run_e2e.sh` 播种的固定 IR 策略 `e2e-ir-detail`
 *  （kind=IR、PLAN=rb / evaluation 15m / execution 3m、可扫描 int 参数 lookback）。
 *  流程：登录 → 校验策略契约 → 创建真实 IR 回测并等待完成 → 打开详情 →
 *  PLAN 锁定表单下扫描单候选 lookback=5 → 断言真实 `/api/backtest/scan` 响应与页面结果。
 *  截图证据落 `E2E_SHOT_DIR`（运行时指向 backend/data/acceptance/...）。
 */
import { expect, test } from "@playwright/test";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const E2E_IR_STRATEGY_ID = "e2e-ir-detail";
// 真实 rb 15m/3m 数据覆盖 2025 年；缩短回测区间减少运行时间。
const IR_SCAN_START_DATE = "2025-01-01";
const IR_SCAN_END_DATE = "2025-03-01";
const evidenceDir = resolveShotDir(process.env.E2E_SHOT_DIR, "ir-scan-real");

interface StrategyVersionBrief {
  version: number;
  kind?: string | null;
  params_schema?: Record<string, unknown> | null;
}

test("真实 IR 回测 + PLAN 锁定参数扫描", async ({ page }) => {
  test.setTimeout(180_000);
  await login(page);

  // 1) 策略契约：最新版本 IR、params_schema 含可扫描 lookback。
  const detailResp = await page.request.get(`/api/strategies/${E2E_IR_STRATEGY_ID}`);
  const detailText = await detailResp.text();
  expect(detailResp.status(), detailText.slice(0, 300)).toBe(200);
  const detail = JSON.parse(detailText) as {
    current_version?: number | null;
    versions?: StrategyVersionBrief[];
  };
  const currentVersion = detail.current_version;
  expect(currentVersion).toBeGreaterThan(0);
  const version = detail.versions?.find((item) => item.version === currentVersion);
  expect(version?.kind).toBe("IR");
  expect(version?.params_schema?.lookback).toMatchObject({ type: "int" });

  // 2) 真实 IR 回测：请求品种/周期由后端按 PLAN 冻结，短区间仅缩短运行。
  const jobResp = await page.request.post("/api/backtest/jobs", {
    data: {
      symbols: ["rb"],
      interval: "day",
      strategy_id: E2E_IR_STRATEGY_ID,
      strategy_version: currentVersion,
      signal_intervals: ["15m"],
      execution_interval: "3m",
      start_date: IR_SCAN_START_DATE,
      end_date: IR_SCAN_END_DATE,
    },
  });
  const jobText = await jobResp.text();
  expect(jobResp.status(), jobText.slice(0, 300)).toBe(202);
  const runId = (JSON.parse(jobText) as { run_id?: string }).run_id ?? "";
  expect(runId).toMatch(/^bt-/);

  await expect
    .poll(
      async () => {
        const resp = await page.request.get(`/api/backtest/runs/${runId}`);
        if (!resp.ok()) return `HTTP_${resp.status()}`;
        const body = (await resp.json()) as { status: string; error?: string | null };
        if (body.status === "FAILED") {
          throw new Error(`真实 IR 回测失败：${body.error ?? "未知错误"}`);
        }
        return body.status;
      },
      { timeout: 120_000, intervals: [500, 1000, 2000] },
    )
    .toBe("SUCCEEDED");

  // 3) 打开详情：报告就绪（导出 JSON）后，IR 最新版本可见扫描入口。
  await page.goto(`/backtest/${runId}`);
  await expect(page.getByRole("button", { name: "导出 JSON" })).toBeVisible({ timeout: 30_000 });
  const scanButton = page.getByTestId("backtest-scan");
  await expect(scanButton).toBeVisible({ timeout: 30_000 });
  await page.screenshot({ path: `${evidenceDir}/00-ir-backtest-detail.png`, fullPage: true });

  await scanButton.click();
  const scanModal = page.getByTestId("backtest-scan-modal");
  await expect(scanModal.getByRole("heading", { name: "参数扫描", exact: true })).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-param-lookback")).toBeVisible();
  await expect(scanModal.getByTestId("backtest-scan-ir-plan-locked")).toContainText(
    "PLAN 固定品种与周期",
  );

  // IR 不适用复权：无复权控件，只有“不适用”说明。
  await expect(scanModal.getByTestId("backtest-scan-roll-adjust")).toHaveCount(0);
  await expect(scanModal.getByTestId("backtest-scan-roll-adjust-ir-note")).toBeVisible();

  // PLAN 固定品种/信号周期/执行周期（Naive 无原生 input，按根 class 断言禁用）。
  await expect(
    scanModal.getByTestId("backtest-scan-instruments").locator(".n-base-selection").first(),
  ).toHaveClass(/n-base-selection--disabled/);
  await expect(scanModal.getByTestId("backtest-scan-signal-15m")).toHaveClass(
    /n-checkbox--disabled/,
  );
  await expect(
    scanModal.getByTestId("backtest-scan-execution-interval").locator(".n-base-selection"),
  ).toHaveClass(/n-base-selection--disabled/);

  // 默认候选 = 网格组合（lookback 默认 3500 → 3500/3501/3502），不乘评估周期。
  await expect(scanModal.getByTestId("backtest-scan-candidate-count")).toContainText("候选 3 组");
  await expect(
    scanModal.getByTestId("backtest-scan-grid-values-0").locator("input"),
  ).toHaveValue("3500, 3501, 3502");
  await page.screenshot({ path: `${evidenceDir}/01-ir-scan-config.png`, fullPage: true });

  // 4) 单候选真实扫描：lookback=5 使回看条件恒真，触发上穿开多。
  await scanModal.getByTestId("backtest-scan-grid-values-0").locator("input").fill("5");
  const scanResponsePromise = page.waitForResponse(
    (resp) => resp.url().includes("/api/backtest/scan") && resp.request().method() === "POST",
    { timeout: 150_000 },
  );
  await scanModal.getByTestId("backtest-scan-submit").click();
  const scanResp = await scanResponsePromise;
  const scanText = await scanResp.text();
  expect(scanResp.status(), `真实 IR 扫描失败：${scanText.slice(0, 300)}`).toBe(200);
  const scanBody = JSON.parse(scanText) as {
    strategy_id?: string | null;
    strategy_version?: number | null;
    candidate_count: number;
    partial: boolean;
    results: { signal_interval: string; execution_interval: string }[];
  };
  expect(scanBody.strategy_id).toBe(E2E_IR_STRATEGY_ID);
  expect(scanBody.strategy_version).toBe(currentVersion);
  expect(scanBody.candidate_count).toBe(1);
  expect(scanBody.partial).toBe(false);
  expect(scanBody.results).toHaveLength(1);
  expect(scanBody.results[0].signal_interval).toBe("15m");
  expect(scanBody.results[0].execution_interval).toBe("3m");

  const resultRow = scanModal.getByTestId("backtest-scan-result-row").first();
  await expect(resultRow).toBeVisible({ timeout: 30_000 });
  await expect(resultRow).toContainText("15m → 3m");
  await page.screenshot({ path: `${evidenceDir}/02-ir-scan-result.png`, fullPage: true });

  // 5) 关闭弹窗。
  await scanModal.getByTestId("backtest-scan-close").click();
  await expect(scanModal).toBeHidden();
});
