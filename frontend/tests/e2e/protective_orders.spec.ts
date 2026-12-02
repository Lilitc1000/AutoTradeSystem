/** E2E：保护单管理页可加载、导航可见；换月联动标记（设计 §14.4）。 */
import { expect, test, type Page, type Route } from "@playwright/test";
import { defaultMockState, installMock, mockAccount, mockProtectiveRow, openTradingDeskTab } from "./e2e_helpers";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

function json(route: Route, body: unknown, status = 200): Promise<void> {
  return route.fulfill({ status, json: body });
}

/** 换月计划（COMPLETED）：保护单带 roll_plan_id 时应显示“已迁移至 new_contract”。 */
const COMPLETED_PLAN = {
  plan_id: "roll-po-1",
  owner_id: 1,
  account_id: 101,
  symbol: "rb",
  old_contract: "rb2701",
  new_contract: "rb2705",
  direction: "LONG",
  trigger_source: "validated_event",
  status: "COMPLETED",
  ownership_kind: "STRATEGY",
  planned_qty: "1",
  strategy_qty: "1",
  manual_qty: "0",
  external_qty: "0",
  cost_unknown_qty: "0",
  reduced_qty: "0",
  close_filled: "1",
  open_filled: "1",
  cost_basis_source: "OWNERSHIP",
  cost_basis_price: "3000",
  event_ts: "2026-01-15T16:30:00",
  decision_ts: "2026-01-15T16:30:00",
  target_exec_bar_ts: "2026-01-16T09:00:00",
  detected_at: "2026-01-15T16:30:05",
  started_at: "2026-01-16T09:00:00",
  finished_at: "2026-01-16T09:00:10",
  attempts: 1,
  last_error: null,
};

test("工作台保护单 Tab 加载", async ({ page }) => {
  await login(page);
  await openTradingDeskTab(page, "protective");
  await expect(page.locator("h1.page-title")).toHaveText("交易工作台");
  await expect(page.getByTestId("desk-tab-protective")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("button", { name: "新建保护单" })).toBeVisible();
});

test("换月联动：保护单显示已迁移标记并跳转换月详情", async ({ page }) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await login(page);
  await installMock(page, defaultMockState([mockAccount(101, "E2E-ROLL-PO", true)]));

  // 后注册的路由优先于 installMock 的 catch-all（LIFO）。
  await page.route("**/api/rolls**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== "GET") return route.continue();
    if (path === "/api/rolls") return json(route, { rolls: [COMPLETED_PLAN] });
    if (path === "/api/rolls/roll-po-1") {
      return json(route, { ...COMPLETED_PLAN, legs: [], events: [], risks: [] });
    }
    return route.continue();
  });
  await page.route("**/api/protective-orders**", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    return json(route, {
      protective_orders: [
        {
          ...mockProtectiveRow({
            id: 7,
            protective_id: "po-roll-new-1",
            account_id: 101,
            contract: "rb2705",
            symbol: "rb",
            instance_id: "inst-roll-1",
          }),
          roll_plan_id: "roll-po-1",
        },
      ],
      account_id: 101,
    });
  });

  await page.goto("/dashboard");
  await openTradingDeskTab(page, "protective");
  const mark = page.getByTestId("protective-roll-mark");
  await expect(mark).toHaveText("已迁移至 rb2705");

  await mark.click();
  await expect(page).toHaveURL(/\/rolls\?plan_id=roll-po-1/);
  await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
  expect(pageErrors).toEqual([]);
});
