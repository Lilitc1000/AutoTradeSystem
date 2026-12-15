/** E2E：保护单/结算跟随激活账号。
 *
 *  数据来自 scripts/seed/seed_e2e_trading_data.py（幂等）：两个 E2E 种子假账号，
 *  各一条保护单与结算记录；不使用 SimNow 真实凭证。
 */
import { expect, test, type Page } from "@playwright/test";
import { installAccountsMock, listAccounts, login, seedAccounts, switchViaTopBar, type AccountRow, openTradingDeskTab } from "./e2e_helpers";

let a: AccountRow | undefined;
let b: AccountRow | undefined;

/** 保护单创建弹窗要求“当前账号有持仓”，而 seed 假账号不能连柜台。
 *  这里只 mock 交易数据接口（账号列表仍由 installAccountsMock 控制），
 *  不创建/激活真实 SIM 账号，避免 trade_gateway 起 CTP worker 刷 error_id=4。
 */
async function installCreatePositionMock(page: Page, accountId: number): Promise<void> {
  const position = {
    id: 0,
    instance_id: "broker",
    contract: "hc2701",
    symbol: "hc",
    direction: "LONG",
    quantity: "1",
    today_quantity: "1",
    yesterday_quantity: "0",
    avg_price: "3000",
    updated_at: new Date().toISOString(),
    account_id: accountId,
    source: "LOCAL",
  };
  await page.route("**/api/trading/positions**", async (route) => {
    const id = Number(new URL(route.request().url()).searchParams.get("account_id"));
    const positions = id === accountId ? [position] : [];
    await route.fulfill({
      json: {
        positions,
        local_positions: positions,
        broker_positions: [],
        source: "LOCAL",
        broker_available: false,
        broker_ok: false,
        broker_checked_at: null,
        account_id: id,
        aggregate: false,
      },
    });
  });
  await page.route("**/api/trading/account-summary**", (route) =>
    route.fulfill({
      json: {
        equity: "111111",
        realized: "0",
        unrealized: "0",
        margin_used: "0",
        available: "111111",
        risk_ratio: "0",
        position_count: 1,
        initial_capital: "1000000",
        pnl_date: null,
        estimated: false,
        source: "LOCAL",
        broker_checked_at: null,
        account_id: accountId,
        aggregate: false,
        pnl_scope: "account",
        daily_pnl_available: true,
        pnl_instances: 1,
        pnl_account_id: accountId,
      },
    }),
  );
  await page.route("**/api/trading/trades**", (route) => route.fulfill({ json: { trades: [] } }));
  await page.route("**/api/trading/orders**", (route) => route.fulfill({ json: { orders: [] } }));
}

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
  await installCreatePositionMock(page, b!.id);
  // 账号 mock 安装后整页重载，工作台 store 才读取 seed 账号。
  await page.goto("/dashboard");
}

test.describe("保护单跟随激活账号", () => {
  test.beforeEach(async ({ page }) => {
    await prepare(page);
    await openTradingDeskTab(page, "protective");
  });

  test("列表/创建跟随 activeId；切换 B 后无 A 行残留", async ({ page }) => {
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toHaveCount(0);

    await switchViaTopBar(page, b!.name);
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toHaveCount(0);

    // 当前 UI 的创建弹窗不显示账号名（S-05 定稿），改用提交体 account_id
    // 验证“创建跟随激活账号 B”；POST 走 mock，避免对假账号触发柜台校验/残留。
    let createBody: Record<string, unknown> | null = null;
    await page.route("**/api/protective-orders**", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      createBody = (route.request().postDataJSON() as Record<string, unknown>) ?? {};
      await route.fulfill({
        json: {
          id: 999001,
          protective_id: "po-e2e-create",
          account_id: b!.id,
          contract: "hc2701",
          status: "ARMED",
        },
      });
    });
    await page.getByTestId("protective-create").click();
    await page.getByTestId("protective-contract").click();
    await page.locator(".n-base-select-option").filter({ hasText: "hc2701" }).click();
    await page.getByTestId("protective-price").locator("input").fill("1");
    await page.getByTestId("protective-submit").click();
    await expect.poll(() => createBody?.account_id).toBe(b!.id);

    // 列表仍只含 B 的真实 seed 行；A 的行不因创建/切换而串入。
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toHaveCount(0);

    await switchViaTopBar(page, a!.name);
    await expect(page.getByTestId("protective-row").filter({ hasText: "rb2701" })).toBeVisible();
    await expect(page.getByTestId("protective-row").filter({ hasText: "hc2701" })).toHaveCount(0);
  });

  test("无激活账号：空态 + 创建禁用 + 不发列表请求", async ({ page }) => {
    await page.route("**/api/accounts", async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          json: {
            accounts: [
              { ...a, is_active: false },
              { ...b, is_active: false },
            ],
          },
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

    await page.goto("/dashboard");
    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("protective-create")).toBeDisabled();
    expect(listRequests).toBe(0);
  });
});

test.describe("结算跟随激活账号", () => {
  test.beforeEach(async ({ page }) => {
    await prepare(page);
    await page.goto("/settlements");
    // 默认 Tab 是“权益”；结算列表/空态在“结算记录”Tab 内（业务默认不改）。
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
  });

  test("A/B 结算隔离；source 显示账号名；导入绑定 activeId", async ({ page }) => {
    await expect(page.getByTestId("settlement-row").filter({ hasText: a!.name })).toBeVisible();
    await expect(page.getByTestId("settlement-row").filter({ hasText: b!.name })).toHaveCount(0);
    await expect(page.getByText(`ctp:${a!.id}`)).toHaveCount(0);

    await switchViaTopBar(page, b!.name);
    await expect(page.getByTestId("settlement-row").filter({ hasText: b!.name })).toBeVisible();
    await expect(page.getByTestId("settlement-row").filter({ hasText: a!.name })).toHaveCount(0);
    await expect(page.getByText(`ctp:${b!.id}`)).toHaveCount(0);

    await page.getByTestId("settlements-import").click();
    const modal = page.getByTestId("settlements-import-modal");
    await expect(page.getByTestId("settlements-import-account")).toContainText(b!.name);

    let importBody: Record<string, unknown> | null = null;
    await page.route("**/api/trading/settlements/import-auto", async (route) => {
      importBody = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({ json: { imported: 1, format: "csv", results: [] } });
    });

    // 导入已改为文件/文本自动识别：无格式下拉、无粘贴框，上传文件即提交文本。
    await modal.getByTestId("settlements-import-file-input").setInputFiles({
      name: "e2e-settlement.csv",
      mimeType: "text/csv",
      buffer: Buffer.from("date,contract,direction,quantity,avg_price\n2026-01-16,rb2701,LONG,1,3000", "utf-8"),
    });
    await expect(modal).toContainText("e2e-settlement.csv");
    await modal.getByTestId("settlements-import-submit").click();
    await expect.poll(() => importBody?.account_id).toBe(b!.id);
  });

  test("无激活账号：空态 + 导入禁用 + 不发结算请求", async ({ page }) => {
    await page.route("**/api/accounts", async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          json: {
            accounts: [
              { ...a, is_active: false },
              { ...b, is_active: false },
            ],
          },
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
    // beforeEach 已切过一次，但本用例重新 goto 后 Tab 回到默认“权益”，需再切。
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("settlements-import")).toBeDisabled();
    expect(settlementRequests).toBe(0);
  });
});
