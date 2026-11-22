/** 策略写操作双击防重 E2E（F-102）。
 *
 *  真实 Chromium + 真实登录会话（E2E 播种账号），只对业务接口做 route mock
 *  （写请求延迟后 500 以保持页面），不依赖真实策略库。
 *
 *  - 策略创建 / 保存新版本 / 创建实例双击只产生一次 POST。
 *  - admin 实盘活跃实例配额由后端 pytest 证据覆盖（见验收报告引用）。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const DETAIL_E2E = {
  id: 11,
  strategy_id: "strat-e2e",
  owner_id: 1,
  owner_username: "e2e",
  name: "E2E 双击策略",
  type: "python",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
  code: "class S: pass",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "class S: pass",
      code_hash: null,
      params_schema: {},
      kind: "CODE",
      plan: { schema_version: 1, rules: [{ id: "s1" }] },
      code_entrypoints: { s1: "S" },
      changelog: "初始版本",
      created_at: "2026-11-13T00:00:00",
    },
  ],
  risk_limits: { max_symbol_margin_pct: "0.30", max_total_margin_pct: "0.90" },
  kind: "CODE",
  runnable: true,
  code_entrypoints: { s1: "S" },
  plan: { schema_version: 1, rules: [{ id: "s1" }] },
  risk_source: "version",
  risk_editable: true,
};

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** 策略详情页公共 mock：详情 + 实例列表 + 账号列表；写请求延迟后 500（保持页面）。 */
async function installStrategyDetailMock(
  page: Page,
  postPattern: RegExp,
  counter: { value: number },
): Promise<void> {
  await page.route(/\/api\/strategies\/instances$/, (route) =>
    route.fulfill({ json: { instances: [] } }),
  );
  await page.route(/\/api\/strategies\/strat-e2e$/, (route) =>
    route.fulfill({ json: DETAIL_E2E }),
  );
  await page.route(/\/api\/accounts$/, (route) =>
    route.fulfill({ json: { accounts: [] } }),
  );
  await page.route(postPattern, async (route) => {
    counter.value += 1;
    await sleep(800);
    await route.fulfill({ status: 500, json: { detail: "e2e-only" } });
  });
}

test.describe("F-102 双击只产生一次写请求", () => {
  test("新建策略双击“创建策略”只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await page.route(/\/api\/market\/instruments$/, (route) =>
      route.fulfill({
        json: {
          instruments: [
            {
              symbol: "rb",
              name: "螺纹钢",
              exchange: "SHFE",
              multiplier: "10",
              tick_size: "1",
              liquidity_group: "RETAIL",
              retail_grade: "HIGH",
              retail_grade_label: "高",
              default_selected: true,
              last_close: 3500,
              prev_close: 3480,
              change_pct: 0.57,
              has_minute: true,
            },
          ],
          liquidity_meta: { default_symbols: ["rb"] },
        },
      }),
    );
    await page.route(/\/api\/strategies\/templates$/, (route) =>
      route.fulfill({ json: { templates: [] } }),
    );
    await page.route(/\/api\/strategies\/ir\/validate$/, (route) =>
      route.fulfill({
        json: {
          valid: true,
          normalized_plan: {},
          plan_hash: "abcdef1234567890",
          normalized_ir: {},
          compiled_hash: "1234567890abcdef",
          warnings: [],
        },
      }),
    );
    await page.route(/\/api\/strategies$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { strategies: [] } });
      }
      counter.value += 1;
      await sleep(800);
      return route.fulfill({ status: 500, json: { detail: "e2e-only" } });
    });
    await page.route(/\/api\/accounts$/, (route) =>
      route.fulfill({ json: { accounts: [] } }),
    );

    await page.goto("/strategies/new");
    await expect(page.getByTestId("wizard-instruments")).toBeVisible();
    // 默认品种由 liquidity_meta.default_symbols 回填；等回填完成再走下一步。
    await expect(page.getByTestId("wizard-instruments")).toContainText("螺纹钢");
    await page
      .locator('[data-testid="wizard-name"] input, input[data-testid="wizard-name"]')
      .first()
      .fill("F102 双击策略");
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("stage-chain")).toBeVisible();
    await page.getByTestId("wizard-next").click();
    await expect(page.getByTestId("wizard-submit")).toBeVisible();

    await page.getByTestId("wizard-submit").dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });

  test("保存新版本双击只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await installStrategyDetailMock(page, /\/api\/strategies\/strat-e2e\/versions$/, counter);

    await page.goto("/strategies/strat-e2e");
    const save = page.getByRole("button", { name: "保存新版本" });
    await expect(save).toBeEnabled();

    await save.dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });

  test("创建实例双击只发一次 POST", async ({ page }) => {
    test.setTimeout(45_000);
    await login(page);
    const counter = { value: 0 };
    await installStrategyDetailMock(page, /\/api\/strategies\/strat-e2e\/instances$/, counter);

    await page.goto("/strategies/strat-e2e");
    await page.getByRole("button", { name: "新建实例" }).click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建运行实例" });
    await expect(modal).toBeVisible();

    await modal.getByRole("button", { name: "创建实例" }).dblclick();
    await page.waitForTimeout(1_400);
    expect(counter.value).toBe(1);
  });
});
