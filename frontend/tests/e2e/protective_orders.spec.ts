/** E2E：保护单管理页可加载、导航可见。 */
import { expect, test, type Page } from "@playwright/test";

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

test("保护单管理页加载", async ({ page }) => {
  await login(page);
  await page.goto("/protective-orders");
  await expect(page.locator("h1.page-title")).toHaveText("保护单");
  await expect(page.getByText("止损 / 止盈 · 只减仓 · OCO")).toBeVisible();
  await expect(page.getByRole("button", { name: "新建保护单" })).toBeVisible();
});
