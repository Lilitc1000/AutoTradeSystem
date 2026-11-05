/** Wave 3 E2E（W3-06/W3-07）：保护单/结算跟随激活账号。
 *
 *  数据来自 scripts/seed/seed_e2e_trading_data.py（幂等）：E2E-W3-A/B 两个假账号，
 *  各一条保护单与结算记录；不使用 SimNow 真实凭证。
 */
import { expect, test, type Page } from "@playwright/test";
import {
  installAccountsMock,
  listAccounts,
  login,
  seedAccounts,
  switchViaTopBar,
  type AccountRow,
} from "./w3_helpers";

let a: AccountRow | undefined;
let b: AccountRow | undefined;

async function prepare(page: Page): Promise<void> {
  await login(page);
  const accounts = await listAccounts(page);
  ({ a, b } = seedAccounts(accounts));
  test.skip(!a || !b, "E2E-W3-A/B seed 账号不存在（run_e2e.sh 应已播种）");
  // admin 账号列表可能含其他 owner 的激活账号；E2E 只暴露 seed 的 A/B，
  // 交易/结算接口仍走真实后端（避免误改真实激活账号/网关连接）。
  await installAccountsMock(page, [
    { ...a!, is_active: true },
    { ...b!, is_active: false },
  ]);
}

test.describe("W3-06 保护单跟随激活账号", () => {
  test.beforeEach(async ({ page }) => {
    await prepare(page);
    await page.goto("/protective-orders");
  });

  test("列表/创建跟随 activeId；切换 B 后无 A 行残留", async ({ page }) => {
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toHaveCount(0);

    await switchViaTopBar(page, b!.name, b!.user_id);
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toHaveCount(0);

    // 创建弹窗账号固定为激活账号 B，提交后列表仍只含 B 的数据。
    await page.getByTestId("protective-create").click();
    await expect(page.getByTestId("protective-create-account")).toContainText(b!.name);
    await page.getByPlaceholder("如 rb2701").fill("i2701");
    await page.getByPlaceholder("触发价格").fill("1");
    await page.getByRole("button", { name: "创建" }).click();
    await expect(page.getByTestId("protective-row").filter({ hasText: "i2701" })).toBeVisible();

    await switchViaTopBar(page, a!.name, a!.user_id);
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "i2701" })).toHaveCount(0);
  });

  test("无激活账号：空态 + 创建禁用 + 不发列表请求", async ({ page }) => {
    await page.route("**/api/accounts", async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          json: { accounts: [{ ...a, is_active: false }, { ...b, is_active: false }] },
        });
      } else {
        await route.continue();
      }
    });
    let listRequests = 0;
    await page.route("**/api/protective-orders*", async (route) => {
      listRequests += 1;
      await route.fulfill({ json: { protective_orders: [] } });
    });

    await page.goto("/protective-orders");
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("protective-create")).toBeDisabled();
    expect(listRequests).toBe(0);
  });
});

test.describe("W3-07 结算跟随激活账号", () => {
  test.beforeEach(async ({ page }) => {
    await prepare(page);
    await page.goto("/settlements");
  });

  test("A/B 结算隔离；source 显示账号名；导入绑定 activeId", async ({ page }) => {
    await expect(page.getByTestId("settlement-row").filter({ hasText: a!.name })).toBeVisible();
    await expect(page.getByTestId("settlement-row").filter({ hasText: b!.name })).toHaveCount(0);
    await expect(page.getByText(`ctp:${a!.id}`)).toHaveCount(0);

    await switchViaTopBar(page, b!.name, b!.user_id);
    await expect(page.getByTestId("settlement-row").filter({ hasText: b!.name })).toBeVisible();
    await expect(page.getByTestId("settlement-row").filter({ hasText: a!.name })).toHaveCount(0);
    await expect(page.getByText(`ctp:${b!.id}`)).toHaveCount(0);

    await page.getByTestId("settlements-import").click();
    await expect(page.getByTestId("settlements-import-account")).toContainText(b!.name);

    let importBody: Record<string, unknown> | null = null;
    await page.route("**/api/trading/settlements/import-csv", async (route) => {
      importBody = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({ json: { imported: 1, results: [] } });
    });

    const modal = page.locator(".n-modal").filter({ hasText: "导入结算单" });
    await modal.locator(".n-base-selection").first().click();
    await page.getByText("CSV（中英文表头）", { exact: true }).click();
    await page
      .getByPlaceholder("粘贴 CTP 结算单文本或 CSV 内容")
      .fill("date,contract,direction,quantity,avg_price\n2026-01-16,rb2701,LONG,1,3000");
    await modal.getByRole("button", { name: "导入", exact: true }).click();
    await expect.poll(() => importBody?.account_id).toBe(b!.id);
  });

  test("无激活账号：空态 + 导入禁用 + 不发结算请求", async ({ page }) => {
    await page.route("**/api/accounts", async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          json: { accounts: [{ ...a, is_active: false }, { ...b, is_active: false }] },
        });
      } else {
        await route.continue();
      }
    });
    let settlementRequests = 0;
    await page.route("**/api/trading/settlements*", async (route) => {
      settlementRequests += 1;
      await route.fulfill({ json: { settlements: [], account_id: null, aggregate: true } });
    });

    await page.goto("/settlements");
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("settlements-import")).toBeDisabled();
    expect(settlementRequests).toBe(0);
  });
});
