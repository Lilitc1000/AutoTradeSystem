/** E2E：行情列表/搜索 → 品种详情 → 图表切换 → 下单确认（不真正提交）。 */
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

test.describe("行情与下单面板", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
  });

  test("搜索 rb → 详情页 → 挂价买多确认弹窗可取消", async ({ page }) => {
    await page.goto("/market");
    await expect(page.locator(".market-card").first()).toBeVisible({ timeout: 15_000 });

    const search = page.getByPlaceholder("搜索品种代码或名称，如 rb / 螺纹钢");
    await search.fill("rb");
    await expect(page.locator(".market-card").first().locator(".mc-symbol")).toHaveText("rb");

    await page.locator(".market-card").first().click();
    await expect(page).toHaveURL(/\/market\/rb/);
    await expect(page.locator(".chart-card")).toBeVisible();
    await expect(page.getByText("五档盘口")).toBeVisible();
    await expect(page.getByRole("button", { name: "买多" })).toBeVisible();

    // 挂价单：只弹确认框，不点击“确认提交”（避免真实下单）
    await page.getByRole("button", { name: "挂价" }).click();
    const priceInput = page.locator(".order-panel .n-input-number input").first();
    await priceInput.fill("3000");
    await page.getByRole("button", { name: "买多" }).click();
    // 确认框标题按动作命名（买多确认），不再使用笼统的“下单确认”
    await expect(page.getByText("买多确认")).toBeVisible();
    await page.getByRole("button", { name: "取消" }).click();
    await expect(page.getByText("买多确认")).toBeHidden();
  });

  test("分时 / K线切换与周期工具栏", async ({ page }) => {
    await page.goto("/market/rb");
    await expect(page.locator(".chart-card")).toBeVisible();

    await page.getByRole("button", { name: "分时" }).click();
    await expect(page.getByRole("button", { name: "分时" })).toHaveClass(/active/);

    await page.getByRole("button", { name: "K线" }).click();
    await expect(page.getByRole("button", { name: "K线" })).toHaveClass(/active/);
    await expect(page.getByRole("button", { name: "日线" })).toBeVisible();
  });
});
