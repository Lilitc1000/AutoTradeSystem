/** E2E：行情列表/搜索 → 品种详情 → 图表切换 → 下单确认（不真正提交）。 */
import { expect, test, type Page } from "@playwright/test";
import { installAccountsMock, listAccounts, seedAccounts } from "./e2e_helpers";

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

/** 下单面板要求“有激活交易账号”。run_e2e 播种的 E2E-W3 假账号默认不激活
 *  （避免 trade_gateway 起真实 CTP worker）；这里只 mock 账号列表/激活，
 *  不创建也不激活真实 SIM 账号，行情等其它接口仍走真实后端。
 *  注：用例内会整页 goto，boots trap 时才能读到 mock 的激活账号。
 */
async function prepareActiveAccount(page: Page): Promise<void> {
  const accounts = await listAccounts(page);
  const { a } = seedAccounts(accounts);
  test.skip(!a, "E2E-W3-A seed 账号不存在（run_e2e.sh 应已播种）");
  await installAccountsMock(page, [{ ...a!, is_active: true }]);
}

/** 隔离栈无 md/tq 行情进程：详情页 quote 不可用会让“买开”永久 disabled。
 *  本用例只验证下单确认交互，mock 一份可执行五档快照，避免把无行情误判为 UI 失败。 */
async function mockExecutableQuote(page: Page): Promise<void> {
  const quote = {
    symbol: "rb",
    contract: "rb2701",
    ts: new Date().toISOString(),
    last: "3000",
    pre_settlement: "2990",
    change_pct: 0.33,
    open: "2995",
    high: "3010",
    low: "2985",
    volume: "100000",
    open_interest: "200000",
    bids: [
      ["2999", "8"],
      ["2998", "10"],
      ["2997", "21"],
      ["2996", "10"],
      ["2995", "17"],
    ],
    asks: [
      ["3001", "23"],
      ["3002", "13"],
      ["3003", "8"],
      ["3004", "16"],
      ["3005", "19"],
    ],
    depth_levels: 5,
    source: "ctp",
    quality: "executable",
    environment: "LIVE",
    change_base_source: "ctp",
    quote_unavailable_reason: null,
    live: true,
  };
  await page.route("**/api/market/quote?symbol=*", (route) =>
    route.fulfill({ json: quote }),
  );
}

test.describe("行情与下单面板", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
    await prepareActiveAccount(page);
  });

  test("搜索 rb → 详情页 → 挂价买开确认弹窗可取消", async ({ page }) => {
    await mockExecutableQuote(page);
    await page.goto("/market");
    await expect(page.locator(".market-card").first()).toBeVisible({ timeout: 15_000 });

    const search = page.getByPlaceholder("搜索品种代码或名称，如 rb / 螺纹钢");
    await search.fill("rb");
    await expect(page.locator(".market-card").first().locator(".mc-symbol")).toHaveText("rb");

    await page.locator(".market-card").first().click();
    await expect(page).toHaveURL(/\/market\/rb/);
    await expect(page.locator(".chart-card")).toBeVisible();
    await expect(page.getByText("五档盘口")).toBeVisible();
    await expect(page.getByRole("button", { name: "买开" })).toBeVisible();

    // 挂价单：只弹确认框，不点击“确认提交”（避免真实下单）
    await page.getByRole("button", { name: "挂价" }).click();
    const priceInput = page.locator(".order-panel .n-input-number input").first();
    await priceInput.fill("3000");
    await page.getByRole("button", { name: "买开" }).click();
    // 确认框标题按动作命名（买开确认），不再使用笼统的“下单确认”
    await expect(page.getByText("买开确认")).toBeVisible();
    await page.getByRole("button", { name: "取消" }).click();
    await expect(page.getByText("买开确认")).toBeHidden();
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
