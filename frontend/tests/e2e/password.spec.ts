/** E2E：工作台登录密码修改 → 新密码登录 → 改回（使用临时 E2E 账号）。 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;
const NEW_PASSWORD = "e2e_new_123456";

async function login(page: Page, password: string): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(password);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

async function changePassword(page: Page, oldPassword: string, newPassword: string): Promise<void> {
  await page.goto("/password");
  await page.getByPlaceholder("当前登录密码").fill(oldPassword);
  await page.getByPlaceholder("至少 8 位，建议字母+数字").fill(newPassword);
  await page.getByPlaceholder("再输一次").fill(newPassword);
  await page.getByRole("button", { name: "确认修改" }).click();
  await expect(page.getByText("密码已更新")).toBeVisible();
}

test("修改密码后用新密码登录，再改回原密码", async ({ page }) => {
  await login(page, PASSWORD!);
  await changePassword(page, PASSWORD!, NEW_PASSWORD);

  await page.getByRole("button", { name: "退出" }).click();
  await expect(page).toHaveURL(/\/login/);
  await login(page, NEW_PASSWORD);

  await changePassword(page, NEW_PASSWORD, PASSWORD!);
  await page.getByRole("button", { name: "退出" }).click();
  // 等 logout 完成（URL 变化发生在 POST /auth/logout 之后）；否则紧接着的
  // goto("/login") 会中断在途登出，cookie 未清而被守卫弹回 /dashboard。
  await expect(page).toHaveURL(/\/login/);
  await login(page, PASSWORD!);
});
