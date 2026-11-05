/** E2E：管理员用户管理页（M4-F-1）。
 * 创建用户 → 实盘授权 → 配额 → 重置密码 → 删除；失败时通过 API 兜底清理。
 * 依赖 scripts/test/run_e2e.sh 播种的 E2E admin。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;
const PREFIX = `e2e_user_${Date.now()}`;

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

async function cleanup(page: Page): Promise<void> {
  if (!USERNAME || !PASSWORD) return;
  const resp = await page.request.get("/api/users");
  if (!resp.ok()) return;
  const body = (await resp.json()) as { users: Array<{ id: number; username: string }> };
  for (const user of body.users) {
    if (user.username.startsWith(PREFIX)) {
      await page.request.delete(`/api/users/${user.id}`);
    }
  }
}

test.describe("用户管理", () => {
  test.afterEach(async ({ page }) => {
    try {
      await cleanup(page);
    } catch {
      // 清理失败不影响用例结论
    }
  });

  test("管理员创建、授权、改配额、重置密码并删除用户", async ({ page }) => {
    await login(page);
    await page.goto("/users");
    await expect(page.locator("h1.page-title")).toHaveText("用户管理");

    const username = `${PREFIX}_A`;
    await page.getByTestId("user-create").click();
    await page.getByTestId("user-create-username").locator("input").fill(username);
    await page.getByTestId("user-create-password").locator("input").fill("e2e_user_123456");
    await page.getByTestId("user-create-submit").click();

    const row = page.getByTestId("user-row").filter({ hasText: username });
    await expect(row).toBeVisible();
    await expect(row).toContainText("普通用户");
    await expect(row).toContainText("未开通");

    await row.getByTestId("user-edit").click();
    await page.locator(".n-modal").getByRole("switch").click();
    await page.getByTestId("user-edit-save").click();
    await expect(row).toContainText("已开通");

    await row.getByTestId("user-quota").click();
    const quotaModal = page.locator(".n-modal");
    await quotaModal.locator("input").first().fill("3");
    await page.getByTestId("user-quota-save").click();
    await expect(row).toContainText("策略 3");

    await row.getByTestId("user-reset").click();
    await page.getByPlaceholder("新密码（至少 8 位）").fill("e2e_new_123456");
    await page.getByPlaceholder("确认新密码").fill("e2e_new_123456");
    await page.getByTestId("user-password-save").click();
    await expect(page.locator(".n-message").filter({ hasText: "密码已重置" })).toBeVisible();

    page.once("dialog", (dialog) => void dialog.accept());
    await row.getByTestId("user-delete").click();
    await expect(row).toHaveCount(0);
  });
});
