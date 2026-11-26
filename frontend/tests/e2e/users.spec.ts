/** E2E：管理员用户管理页（M4-F-1）。
 * 创建用户 → 实盘授权 → 配额 → 重置密码 → 删除；失败时通过 API 兜底清理。
 * 依赖 scripts/test/run_e2e.sh 播种的 E2E admin。
 */
import { expect, test, type Locator, type Page } from "@playwright/test";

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

  test("弹窗内显示校验错误，且打开新弹窗清空旧错误", async ({ page }) => {
    await login(page);
    await page.goto("/users");
    await expect(page.locator("h1.page-title")).toHaveText("用户管理");

    // 新建用户：校验失败必须显示在弹窗内，不能落到页面级 alert（被遮罩挡住）。
    await page.getByTestId("user-create").click();
    const createModal = page.locator(".n-modal").filter({ hasText: "新建用户" });
    await page.getByTestId("user-create-submit").click();
    await expect(createModal.getByTestId("user-create-error")).toBeVisible();
    await expect(createModal.getByTestId("user-create-error")).toContainText("请填写用户名");
    await expect(page.getByTestId("users-error-retry")).toHaveCount(0);
    await page.getByTestId("user-create-cancel").click();

    // 打开重置密码弹窗：不得带出上一个弹窗的错误。
    const row = page.getByTestId("user-row").first();
    await row.getByTestId("user-reset").click();
    const passwordModal = page.locator(".n-modal").filter({ hasText: "重置密码" });
    await expect(passwordModal).toBeVisible();
    await expect(passwordModal.getByTestId("user-password-error")).toHaveCount(0);
    await page.getByTestId("user-password-save").click();
    await expect(passwordModal.getByTestId("user-password-error")).toContainText("密码至少 8 位");
    await expect(page.getByTestId("users-error-retry")).toHaveCount(0);
  });

  test("提交中遮罩/ESC/关闭按钮不可用，失败错误仍在弹窗内", async ({ page }) => {
    await login(page);

    // 所有写请求延迟 1.2s 后返回 409：制造「提交中」窗口，并让失败留在弹窗内。
    // GET（列表）继续走真实后端。
    await page.route(/\/api\/users(?:\/\d+(?:\/quota|\/reset-password)?)?$/, async (route) => {
      if (route.request().method() === "GET") {
        await route.continue();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 1200));
      await route.fulfill({
        status: 409,
        contentType: "application/json",
        body: JSON.stringify({ detail: "用户名已存在，请修改后重试" }),
      });
    });

    await page.goto("/users");
    await expect(page.locator("h1.page-title")).toHaveText("用户管理");

    /** 提交中的弹窗：遮罩/ESC/X 都不能关闭；失败后错误仍在弹窗内；请求结束后恢复可关闭。 */
    async function expectGuardedDuringSubmit(
      modal: Locator,
      submitId: string,
      cancelId: string,
      errorId: string,
    ): Promise<void> {
      await page.getByTestId(submitId).click();
      await expect(page.getByTestId(submitId)).toHaveClass(/n-button--loading/);
      await expect(page.getByTestId(cancelId)).toBeDisabled();

      // 提交中：点遮罩、按 ESC 都不关闭（body-wrapper 覆盖遮罩，locator.click 会被拦截，
      // 必须用坐标点击走真实 clickoutside）；关闭按钮不渲染。
      await page.mouse.click(4, 4);
      await page.waitForTimeout(400); // 覆盖 250ms 离场过渡：真关闭时此刻应已卸载
      await expect(modal).toBeVisible();
      await page.keyboard.press("Escape");
      await page.waitForTimeout(400);
      await expect(modal).toBeVisible();
      await expect(modal.locator(".n-card-header__close")).toHaveCount(0);

      // 请求失败：错误留在弹窗内，页面级 alert 不出现，弹窗不关闭。
      await expect(modal.getByTestId(errorId)).toContainText("用户名已存在");
      await expect(modal).toBeVisible();
      await expect(page.getByTestId("users-error-retry")).toHaveCount(0);

      // 提交结束后恢复默认行为：点遮罩可关闭（证明上面的「不关闭」不是空转）。
      await page.mouse.click(4, 4);
      await expect(modal).toHaveCount(0);
    }

    // 1) 新建用户
    await page.getByTestId("user-create").click();
    const createModal = page.getByTestId("user-create-modal");
    await expect(createModal).toBeVisible();
    await page.getByTestId("user-create-username").locator("input").fill(`${PREFIX}_guard`);
    await page.getByTestId("user-create-password").locator("input").fill("e2e_user_123456");
    await expectGuardedDuringSubmit(createModal, "user-create-submit", "user-create-cancel", "user-create-error");

    const row = page.getByTestId("user-row").first();

    // 2) 编辑权限
    await row.getByTestId("user-edit").click();
    const editModal = page.getByTestId("user-edit-modal");
    await expect(editModal).toBeVisible();
    await expectGuardedDuringSubmit(editModal, "user-edit-save", "user-edit-cancel", "user-edit-error");

    // 3) 配额设置
    await row.getByTestId("user-quota").click();
    const quotaModal = page.getByTestId("user-quota-modal");
    await expect(quotaModal).toBeVisible();
    await expectGuardedDuringSubmit(quotaModal, "user-quota-save", "user-quota-cancel", "user-quota-error");

    // 4) 重置密码
    await row.getByTestId("user-reset").click();
    const passwordModal = page.getByTestId("user-password-modal");
    await expect(passwordModal).toBeVisible();
    await page.getByPlaceholder("新密码（至少 8 位）").fill("e2e_new_123456");
    await page.getByPlaceholder("确认新密码").fill("e2e_new_123456");
    await expectGuardedDuringSubmit(passwordModal, "user-password-save", "user-password-cancel", "user-password-error");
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
    // S-11：用户列表只显示 username + 创建日期，不再渲染 #ID
    await expect(row).toContainText("创建于");
    await expect(row).not.toContainText("#");

    await row.getByTestId("user-edit").click();
    await page.locator(".n-modal").getByRole("switch").click();
    await page.getByTestId("user-edit-save").click();
    await expect(row).toContainText("已开通");

    await row.getByTestId("user-quota").click();
    const quotaModal = page.locator(".n-modal");
    // S-11：配额弹窗不显示用户名
    await expect(quotaModal).not.toContainText(username);
    await quotaModal.locator("input").first().fill("3");
    await page.getByTestId("user-quota-save").click();
    await expect(row).toContainText("策略 3");

    await row.getByTestId("user-reset").click();
    await page.getByPlaceholder("新密码（至少 8 位）").fill("e2e_new_123456");
    await page.getByPlaceholder("确认新密码").fill("e2e_new_123456");
    await page.getByTestId("user-password-save").click();
    await expect(page.locator(".n-message").filter({ hasText: "密码已重置" })).toBeVisible();

    // S-11：删除前必须说明级联影响；先断言确认文案再 accept，避免误删不可恢复。
    // 原生 confirm 会阻塞页面，click 必须与 dialog 处理并发等待，否则 click 永远不返回。
    const dialogPromise = page.waitForEvent("dialog");
    const clickPromise = row.getByTestId("user-delete").click();
    const dialog = await dialogPromise;
    const message = dialog.message();
    expect(message).toContain(username);
    expect(message).toContain("策略");
    expect(message).toContain("实例");
    expect(message).toContain("回测");
    expect(message).toContain("交易账号");
    expect(message).toContain("保护单");
    expect(message).toContain("历史订单");
    expect(message).toContain("成交");
    expect(message).toContain("结算");
    expect(message).toContain("不可恢复");
    await dialog.accept();
    await clickPromise;
    await expect(row).toHaveCount(0);
  });
});
