/** 策略库（B-015）：用户入口只保留 SIM/LIVE，默认 SIM；历史 SHADOW 显示待迁移且不可启动。
 *
 *  策略数据用 page.route mock，避免依赖真实策略库/账号权限；登录仍走 E2E 播种账号。
 */
import { expect, test } from "@playwright/test";
import { login } from "./w3_helpers";

const BRIEF = {
  id: 1,
  strategy_id: "trend",
  name: "趋势策略",
  type: "PYTHON",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-01T09:00:00",
};

const DETAIL = {
  ...BRIEF,
  code: "# demo strategy",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "# demo strategy",
      code_hash: "abcdef1234567890",
      params_schema: {},
      changelog: "初始版本",
      created_at: "2026-11-01T09:00:00",
    },
  ],
};

const INSTANCES = {
  instances: [
    {
      instance_id: "legacy-shadow-1",
      strategy_pk: 1,
      strategy_version_pk: 1,
      param_version: 1,
      mode: "SHADOW",
      status: "STOPPED",
      subscriptions: [{ symbol: "rb", interval: "15m" }],
      capital_slice: "1000000",
      slice_peak: "0",
      daily_pnl: "0",
      state: {},
      last_bar_ts: null,
      last_heartbeat_at: null,
      last_error: null,
      created_at: "2026-11-01T09:00:00",
      updated_at: "2026-11-01T09:00:00",
    },
  ],
};

test.describe("策略库用户入口", () => {
  test.beforeEach(async ({ page }) => {
    await page.route(/\/api\/strategies$/, (route) =>
      route.fulfill({ json: { strategies: [BRIEF] } }),
    );
    await page.route(/\/api\/strategies\/trend$/, (route) =>
      route.fulfill({ json: DETAIL }),
    );
    await page.route(/\/api\/strategies\/instances$/, (route) =>
      route.fulfill({ json: INSTANCES }),
    );
  });

  test("新建实例只提供 SIM/LIVE 且默认 SIM", async ({ page }) => {
    await login(page);
    await page.goto("/strategies");
    await page.locator(".strategy-item").first().click();
    await page.getByRole("button", { name: "新建实例" }).click();

    const modal = page.locator(".modal-card").filter({ hasText: "新建运行实例" });
    await expect(modal).toBeVisible();
    await expect(modal.getByText("SIM（仿真成交）", { exact: true })).toBeVisible();

    const modeItem = modal.locator(".n-form-item").filter({ hasText: "运行模式" });
    await modeItem.locator(".n-base-selection").click();
    const options = page.locator(".n-base-select-option");
    await expect(options).toHaveCount(2);
    await expect(options.nth(0)).toContainText("SIM");
    await expect(options.nth(1)).toContainText("LIVE");
    await expect(page.getByText(/SHADOW|影子/)).toHaveCount(0);
  });

  test("历史 SHADOW 实例显示待迁移并禁用启动", async ({ page }) => {
    await login(page);
    await page.goto("/strategies");
    await page.locator(".strategy-item").first().click();
    await page.locator(".n-tabs-tab").filter({ hasText: "运行实例" }).click();

    const row = page.locator(".instance-row").filter({ hasText: "legacy-shadow-1" });
    await expect(row).toBeVisible();
    await expect(row.getByText("待迁移", { exact: true })).toBeVisible();
    await expect(row.getByText("历史实例待迁移，暂不可启动")).toBeVisible();
    await expect(row.getByRole("button", { name: "启动" })).toBeDisabled();
  });
});
