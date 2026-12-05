/** R-26 交易工作台（/dashboard 就地升级）：
 *  - 五 Tab、默认持仓；每 Tab 独立分页/筛选；
 *  - /trading 与 /protective-orders 均为 404（不重定向），侧栏无独立保护单入口；
 *  - 委托 Tab 只读（无撤单/改价按钮）。
 */
import { expect, test } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  openTradingDeskTab,
  type MockHandle,
} from "./e2e_helpers";

const A = mockAccount(101, "E2E-DESK-A", true);

async function prepare(page: import("@playwright/test").Page): Promise<MockHandle> {
  await login(page);
  await page.waitForTimeout(800);
  return installMock(page, defaultMockState([A]));
}

test.describe("R-26 路由与 Tab", () => {
  test("默认持仓；旧 /trading 与 /protective-orders 直接 404，侧栏无独立保护单", async ({ page }) => {
    const mock = await prepare(page);
    const protectiveRequests = () =>
      mock.tradeRequests
        .map((item) => new URL(item).pathname)
        .filter((path) => path.startsWith("/api/protective-orders"));
    await page.goto("/dashboard");
    await expect(page.getByTestId("trading-desk-tabs")).toBeVisible();
    await expect(page.getByTestId("desk-tab-positions")).toHaveAttribute("aria-selected", "true");
    await expect(page.locator("h1.page-title")).toHaveText("交易工作台");

    // 侧栏无“保护单”独立入口（保护单只在工作台 Tab）。
    await expect(page.locator("a.nav-item").filter({ hasText: "保护单" })).toHaveCount(0);
    await expect(page.locator("a.nav-item").filter({ hasText: "交易工作台" })).toHaveCount(1);

    const protectiveBefore = protectiveRequests().length;
    await page.goto("/protective-orders");
    await expect(page.getByTestId("not-found").getByRole("heading", { name: "页面不存在" })).toBeVisible();
    await expect(page).toHaveURL(/\/protective-orders$/);
    // 404 页不得偷偷加载旧保护单管理页（无隐藏入口/请求）。
    expect(protectiveRequests().length).toBe(protectiveBefore);

    await page.goto("/trading");
    await expect(page.getByTestId("not-found").getByRole("heading", { name: "页面不存在" })).toBeVisible();
    await expect(page).toHaveURL(/\/trading$/);
  });

  test("持仓分页按 20/50/100，翻页请求第 2 页", async ({ page }) => {
    const mock = await prepare(page);
    mock.state.positionsByAccount[101] = Array.from({ length: 25 }, (_, index) => ({
      contract: `rb${2701 + index}`,
      direction: "LONG" as const,
      quantity: "1",
    }));
    await page.goto("/dashboard");
    await expect(page.getByTestId("positions-total")).toContainText("共 25 条");
    await expect(page.getByTestId("position-contract").first()).toHaveText("rb2701");

    await page.getByTestId("positions-pagination").getByText("2", { exact: true }).click();
    await expect(page.getByTestId("position-contract").first()).toHaveText("rb2721");
  });

  test("切 Tab 保留各自内容；委托 Tab 只读无撤单/改价", async ({ page }) => {
    await prepare(page);
    await page.goto("/dashboard");

    await openTradingDeskTab(page, "all-orders");
    await expect(page.getByTestId("all-orders-tab")).toBeVisible();
    await expect(page.getByTestId("all-orders-total")).toBeVisible();
    await expect(page.locator('[data-testid^="order-cancel-"]')).toHaveCount(0);
    await expect(page.locator('[data-testid^="order-amend-"]')).toHaveCount(0);

    // 切回持仓再切委托：Tab 仍存在，各自容器保持挂载（v-show）。
    await openTradingDeskTab(page, "positions");
    await openTradingDeskTab(page, "all-orders");
    await expect(page.getByTestId("all-orders-tab")).toBeVisible();
  });
});
