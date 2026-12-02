/** E2E 常用场景（P1 补）：
 *  1. 守卫：未登录访问业务页 → 重定向 /login
 *  2. 登录成功 → 进入总览（需 E2E_USERNAME/E2E_PASSWORD，缺则跳过）
 *  3. 侧边栏导航切换（回归：导航后被弹回需刷新才能显示的问题）
 *  4. 行情中心加载品种卡片（回归：Sparkline closes 缺失导致页面崩）
 *  5. 未登录交易账号 → 总览显示引导（有激活账号则动态跳过）
 */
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

test.describe("守卫", () => {
  test("未登录访问 /dashboard → 重定向 /login", async ({ page }) => {
    await page.goto("/dashboard");
    await expect(page).toHaveURL(/\/login/);
    await expect(page.getByText("请登录")).toBeVisible();
  });

  test("错误密码 → 留在登录页并显示错误", async ({ page }) => {
    test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
    await page.goto("/login");
    await page.getByPlaceholder("用户名").fill(USERNAME!);
    await page.getByPlaceholder("密码").fill("definitely-wrong-password");
    await page.getByRole("button", { name: "登录" }).click();
    await expect(page).toHaveURL(/\/login/);
    await expect(page.locator(".n-alert")).toBeVisible();
  });
});

test.describe("登录后主流程", () => {
  test("登录成功 → 交易工作台，侧边栏切换页面无需刷新", async ({ page }) => {
    await login(page);
    // 侧边栏：行情中心
    await page.getByRole("link", { name: /行情中心/ }).click();
    await expect(page).toHaveURL(/\/market/);
    await expect(page.getByRole("heading", { name: "行情中心" })).toBeVisible();
    // 回到交易工作台
    await page.getByRole("link", { name: /交易工作台/ }).click();
    await expect(page).toHaveURL(/\/dashboard/);
  });

  test("行情中心加载品种卡片（sparkline 数据缺失不崩页）", async ({ page }) => {
    await login(page);
    await page.goto("/market");
    await expect(page.locator(".market-card").first()).toBeVisible({ timeout: 15_000 });
    const count = await page.locator(".market-card").count();
    expect(count).toBeGreaterThanOrEqual(10);
    // 卡片含代码与价格
    await expect(page.locator(".market-card").first().locator(".mc-symbol")).toContainText(/^[a-zA-Z]+$/);
  });

  test("交易工作台：未激活交易账号 → 显示引导；已激活 → 显示账号信息", async ({ page }) => {
    await login(page);
    await page.goto("/dashboard");
    // 文案对齐当前总览空态（原断言 /尚未登录交易账号/ 已过期）。
    const guide = page.getByText(/未激活交易账号——资金/);
    const info = page.getByText(/当前交易账号/);
    // 两种状态二选一可见（取决于环境是否有激活账号）
    await expect(guide.or(info).first()).toBeVisible({ timeout: 10_000 });
  });

  test("退出登录 → 回登录页", async ({ page }) => {
    await login(page);
    await page.getByRole("button", { name: "退出" }).click();
    await expect(page).toHaveURL(/\/login/);
  });
});
