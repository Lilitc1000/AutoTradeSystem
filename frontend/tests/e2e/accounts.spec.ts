/** E2E：交易账号手动添加 + 顶栏/账号页切换（P1）。
 *
 *  运行前提：dev 环境已起（frontend 8673 + api_dashboard + db/redis），
 *  且 E2E_USERNAME/E2E_PASSWORD 对应 web_users 中已存在的账号。
 *  `bash scripts/test/run_e2e.sh` 会自动播种 e2e_admin 并启动 Playwright 容器。
 *
 *  用例结束时通过 API 删除本次创建的账号，并恢复测试前的激活账号。
 */
import { expect, test, type Page } from "@playwright/test";

const USERNAME = process.env.E2E_USERNAME;
const PASSWORD = process.env.E2E_PASSWORD;
const PREFIX = `E2E-${Date.now()}`;

type AccountRow = {
  id: number;
  name: string;
  broker_id: string;
  user_id: string;
  md_front: string;
  trade_front: string;
  is_active: boolean;
};

async function login(page: Page): Promise<void> {
  test.skip(!USERNAME || !PASSWORD, "E2E_USERNAME/E2E_PASSWORD 未配置");
  await page.goto("/login");
  await page.getByPlaceholder("用户名").fill(USERNAME!);
  await page.getByPlaceholder("密码").fill(PASSWORD!);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/dashboard/);
}

async function listAccounts(page: Page): Promise<AccountRow[]> {
  const resp = await page.request.get("/api/accounts");
  expect(resp.ok()).toBeTruthy();
  return (await resp.json()).accounts as AccountRow[];
}

function field(page: Page, testId: string) {
  return page.getByTestId(testId).locator("input");
}

async function addAccount(page: Page, name: string, userId: string): Promise<void> {
  await page.getByTestId("account-create").click();
  await field(page, "account-name").fill(name);
  await field(page, "account-broker-id").fill("9999");
  await field(page, "account-user-id").fill(userId);
  await field(page, "account-password").fill("e2e-pass-123");
  await field(page, "account-auth-code").fill("0000000000000000");
  await field(page, "account-app-id").fill("simnow_client_test");
  await field(page, "account-md-front").fill("tcp://182.254.243.31:30011");
  await field(page, "account-trade-front").fill("tcp://182.254.243.31:30001");
  await page.getByTestId("account-save").click();
  await expect(page.getByTestId("account-card").filter({ hasText: name })).toBeVisible();
}

async function switchViaTopBar(page: Page, name: string, userId: string): Promise<void> {
  await page.getByTestId("account-switcher").click();
  const label = `${name}（${userId}）`;
  const option = page
    .getByRole("option", { name: label })
    .or(page.locator(".n-base-select-option").filter({ hasText: label }));
  await option.first().click();
}

test.describe("交易账号：添加与切换", () => {
  let originalActiveId: number | null = null;

  test.beforeEach(async ({ page }) => {
    await login(page);
    originalActiveId = (await listAccounts(page)).find((a) => a.is_active)?.id ?? null;
    await page.goto("/accounts");
    await expect(page.getByRole("heading", { name: "交易账号", level: 1 })).toBeVisible();
  });

  test.afterEach(async ({ page }) => {
    if (!USERNAME || !PASSWORD) return;
    try {
      const accounts = await listAccounts(page);
      for (const account of accounts) {
        if (account.name.startsWith(PREFIX)) {
          await page.request.delete(`/api/accounts/${account.id}`);
        }
      }
      if (originalActiveId !== null) {
        await page.request.post(`/api/accounts/${originalActiveId}/activate`);
      }
    } catch {
      // 清理失败不影响用例结论（下次运行用新前缀）
    }
  });

  test("添加两个账号，顶栏切换 + 账号页设为使用均正确", async ({ page }) => {
    const nameA = `${PREFIX}-A`;
    const nameB = `${PREFIX}-B`;
    const stamp = Date.now();
    const userIdA = `e2e${stamp}a`;
    const userIdB = `e2e${stamp}b`;

    await addAccount(page, nameA, userIdA);
    await addAccount(page, nameB, userIdB);

    const cardA = page.getByTestId("account-card").filter({ hasText: nameA });
    const cardB = page.getByTestId("account-card").filter({ hasText: nameB });
    await expect(cardA).toBeVisible();
    await expect(cardB).toBeVisible();

    // 顶栏下拉切换 → 账号页标签应实时跟随（无需刷新）
    await switchViaTopBar(page, nameB, userIdB);
    await expect(cardB.getByText("使用中")).toBeVisible();
    await expect(cardA.getByText("未激活")).toBeVisible();

    // 账号页按钮切换 → 顶栏与标签同步
    await cardA.getByTestId("account-activate").click();
    await expect(cardA.getByText("使用中")).toBeVisible();
    await expect(cardB.getByText("未激活")).toBeVisible();

    // UI 删除路径（afterEach 只负责兜底清理 A 与恢复原激活账号）
    await cardB.getByTestId("account-delete").click();
    await expect(cardB).toBeHidden();
  });

  test("重复账号 → 409 友好提示，取消后错误消失", async ({ page }) => {
    const active = (await listAccounts(page)).find((a) => a.is_active);
    test.skip(!active, "无激活账号");

    await page.getByTestId("account-create").click();
    await field(page, "account-name").fill(`${PREFIX}-DUP`);
    await field(page, "account-broker-id").fill(active!.broker_id);
    await field(page, "account-user-id").fill(active!.user_id);
    await field(page, "account-password").fill("e2e-pass-123");
    await field(page, "account-auth-code").fill("0000000000000000");
    await field(page, "account-md-front").fill(active!.md_front);
    await field(page, "account-trade-front").fill(active!.trade_front);
    await page.getByTestId("account-save").click();

    const alert = page.locator(".n-alert").first();
    await expect(alert).toContainText("已存在");
    await expect(alert).not.toContainText("500");

    await page.getByTestId("account-cancel").click();
    await expect(page.locator(".n-alert")).toBeHidden();
  });
});
