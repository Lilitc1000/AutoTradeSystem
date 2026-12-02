/** W12-B / S-07 成交详情 / 成交动态 / K 线买卖点（定向 E2E，成交接口 mock）。
 *
 *  只验证本批前端行为：
 *  - 成交动态只含成交（不混挂单/撤单），状态中文，行点击打开 C06b 详情；
 *  - 详情字段齐全，缺失字段显示“未知”；
 *  - K 线买卖点按当前周期定位、点击打开同一详情；平多/平空区分；
 *  - 真实成交事件 BLOCKED（B-002/B-006），本 spec 用注入 fixture 验 UI。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, openTradingDeskTab } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const A = mockAccount(101, "E2E-B-TRADE-A", true);
/** 截图落盘到验收证据目录（容器内 /workspace/backend/...）。 */
const SHOT_DIR = resolveShotDir(process.env.TRADE_DETAIL_SHOT_DIR, "trade-detail");

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(300);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

const BARS_DAY = [
  {
    ts: "2026-11-09T00:00:00",
    open: 2980,
    high: 2995,
    low: 2970,
    close: 2990,
    volume: 800,
    open_interest: 90,
  },
  {
    ts: "2026-11-10T00:00:00",
    open: 2990,
    high: 3015,
    low: 2985,
    close: 3005,
    volume: 1000,
    open_interest: 100,
  },
];

const BARS_1M = [
  {
    ts: "2026-11-10T09:00:00",
    open: 2990,
    high: 2995,
    low: 2988,
    close: 2992,
    volume: 20,
    open_interest: 100,
  },
  {
    ts: "2026-11-10T09:01:00",
    open: 2992,
    high: 3000,
    low: 2990,
    close: 2998,
    volume: 30,
    open_interest: 100,
  },
  {
    ts: "2026-11-10T09:02:00",
    open: 2998,
    high: 3005,
    low: 2996,
    close: 3004,
    volume: 25,
    open_interest: 100,
  },
];

interface MockTrade {
  id: number;
  order_pk: number;
  quantity: string;
  price: string;
  commission: string;
  ts: string;
  account_id: number;
  order_id: string;
  instance_id: string;
  symbol: string;
  contract: string;
  direction: "LONG" | "SHORT";
  offset: string;
  pnl: string | null;
}

const TRADES: MockTrade[] = [
  {
    id: 102,
    order_pk: 2,
    quantity: "2",
    price: "3010",
    commission: "2.5",
    ts: "2026-11-10T09:01:20",
    account_id: 101,
    order_id: "ORD-2",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE",
    pnl: "120",
  },
  {
    id: 101,
    order_pk: 1,
    quantity: "2",
    price: "3000",
    commission: "0",
    ts: "2026-11-10T09:00:10",
    account_id: 101,
    order_id: "ORD-1",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  },
  {
    id: 103,
    order_pk: 3,
    quantity: "1",
    price: "70000",
    commission: "3",
    ts: "2026-11-10T09:02:00",
    account_id: 101,
    order_id: "ORD-3",
    instance_id: "manual",
    symbol: "cu",
    contract: "cu2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  },
];

const DETAILS: Record<number, Record<string, unknown>> = {
  102: {
    id: 102,
    account_id: 101,
    order_id: "ORD-2",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE",
    quantity: "2",
    price: "3010",
    commission: "2.5",
    trade_id: "T-102",
    trade_date: "20261110",
    ts: "2026-11-10T09:01:20",
    pnl: "120",
    pnl_source: "fifo",
    unknown_fields: [],
  },
  101: {
    id: 101,
    account_id: 101,
    order_id: "ORD-1",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "2",
    price: "3000",
    commodity: null,
    commission: null,
    trade_id: null,
    trade_date: null,
    ts: "2026-11-10T09:00:10",
    pnl: null,
    pnl_source: "not_applicable",
    unknown_fields: ["commission", "trade_id", "trade_date", "pnl"],
  },
};

function stateWithRb() {
  const state = defaultMockState([A]);
  state.positionsByAccount = {
    101: [{ contract: "rb2701", direction: "LONG", quantity: "2" }],
  };
  return state;
}

/** 成交列表/详情 mock：后注册优先，覆盖 e2e_helpers 的空成交。 */
async function installTradesMock(page: Page) {
  await page.route("**/api/trading/trades**", async (route) => {
    const url = new URL(route.request().url());
    const detail = /^\/api\/trading\/trades\/(\d+)$/.exec(url.pathname);
    if (detail) {
      const id = Number(detail[1]);
      const body = DETAILS[id];
      if (!body) {
        return route.fulfill({
          status: 404,
          json: {
            detail: { code: "TRADE_NOT_FOUND", message: "成交不存在", context: { trade_pk: id } },
          },
        });
      }
      return route.fulfill({ json: body });
    }
    return route.fulfill({
      json: { trades: TRADES, account_id: 101, aggregate: false },
    });
  });
}

/** 行情 bars mock：按 interval 返回对应周期（验证标记随周期重新定位）。 */
async function installBarsMock(page: Page) {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    const interval = url.searchParams.get("interval") ?? "day";
    return route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval,
        bars: interval === "1m" ? BARS_1M : BARS_DAY,
        source: "e2e",
      },
    });
  });
}

test.describe("S-07 成交动态与详情", () => {
  test("动态只含成交；点击行打开详情；缺失字段显示未知", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    await installTradesMock(page);
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "trades");

    const feed = page.getByTestId("trades-tab");
    await expect(feed).toBeVisible({ timeout: 15_000 });
    await expect(page.locator('[data-testid^="trade-detail-"]')).toHaveCount(3);
    await shot(page, "s07-trade-feed-dark");
    // 成交动态不混入挂单/撤单状态
    await expect(feed).not.toContainText("已报");
    await expect(feed).not.toContainText("已撤销");
    await expect(feed).toContainText("平多");
    await expect(feed).toContainText("买多");

    // 平仓成交：字段齐全
    await page.getByTestId("trade-detail-102").click();
    const detail = page.getByTestId("trade-detail-body");
    await expect(detail).toBeVisible();
    await expect(page.getByTestId("trade-detail-contract")).toHaveText("rb2701");
    await expect(page.getByTestId("trade-detail-direction")).toHaveText("空");
    await expect(page.getByTestId("trade-detail-offset")).toHaveText("平仓");
    await expect(page.getByTestId("trade-detail-price")).toHaveText("3,010.00");
    await expect(page.getByTestId("trade-detail-quantity")).toHaveText("2");
    await expect(page.getByTestId("trade-detail-order-id")).toHaveText("ORD-2");
    await expect(page.getByTestId("trade-detail-commission")).toHaveText("2.50");
    await expect(page.getByTestId("trade-detail-pnl")).toContainText("120.00");
    await page.getByRole("button", { name: "关闭" }).click();
    await expect(detail).toBeHidden();

    // 开仓成交：手续费/成交编号/成交日期/盈亏缺失 → 未知
    await page.getByTestId("trade-detail-101").click();
    await expect(detail).toBeVisible();
    await expect(page.getByTestId("trade-detail-order-id")).toHaveText("ORD-1");
    await expect(page.getByTestId("trade-detail-commission")).toHaveText("未知");
    await expect(page.getByTestId("trade-detail-trade-id")).toHaveText("未知");
    await expect(page.getByTestId("trade-detail-trade-date")).toHaveText("未知");
    await expect(page.getByTestId("trade-detail-pnl")).toContainText("未知");
  });
});

test.describe("S-07 K 线买卖点", () => {
  test("按当前周期定位，点击标记打开同一详情；平多/平空区分", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    await installTradesMock(page);
    await installBarsMock(page);
    await page.goto("/market/rb");

    // 只显示当前品种；日线上两笔成交落在同一交易日 bar
    const marker101 = page.getByTestId("kline-trade-marker-101");
    const marker102 = page.getByTestId("kline-trade-marker-102");
    await expect(marker101).toBeVisible({ timeout: 15_000 });
    await expect(marker102).toBeVisible();
    await expect(page.getByTestId("kline-trade-marker-103")).toHaveCount(0);
    await shot(page, "s07-kline-markers-dark");
    await page.locator(".topbar").getByText("暗色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect(marker101).toBeVisible();
    await shot(page, "s07-kline-markers-light");
    await page.locator(".topbar").getByText("亮色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    const day101 = await marker101.boundingBox();
    const day102 = await marker102.boundingBox();
    expect(day101).not.toBeNull();
    expect(day102).not.toBeNull();
    expect(Math.abs(day101!.x - day102!.x)).toBeLessThan(2);

    // 平多标记点击 → 同一个成交详情
    await marker102.click();
    const detail = page.getByTestId("trade-detail-body");
    await expect(detail).toBeVisible();
    await expect(page.getByTestId("trade-detail-offset")).toHaveText("平仓");
    await expect(page.getByTestId("trade-detail-order-id")).toHaveText("ORD-2");
    await page.getByRole("button", { name: "关闭" }).click();
    await expect(detail).toBeHidden();

    // 切到 1 分：两笔成交落到不同分钟 bar（按当前周期重新定位）
    await page.getByRole("button", { name: "1分", exact: true }).click();
    await expect
      .poll(async () => {
        const a = await marker101.boundingBox();
        const b = await marker102.boundingBox();
        return a && b ? Math.abs(a.x - b.x) : 0;
      })
      .toBeGreaterThan(2);

    // 开仓标记点击 → 同一详情（缺失字段未知）
    await marker101.click();
    await expect(detail).toBeVisible();
    await expect(page.getByTestId("trade-detail-order-id")).toHaveText("ORD-1");
    await expect(page.getByTestId("trade-detail-commission")).toHaveText("未知");
  });
});

test.describe("S-07 成交动态三态", () => {
  test("空态：已就绪且无成交显示“暂无成交”", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "trades");
    await expect(page.getByTestId("trades-empty")).toContainText("暂无成交", { timeout: 15_000 });
    await shot(page, "s07-feed-empty");
  });

  test("加载态：成交请求未返回时显示加载中，不冒充空态", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    let release!: () => void;
    await page.route("**/api/trading/trades**", async (route) => {
      await new Promise<void>((resolve) => {
        release = resolve;
      });
      return route.fallback();
    });
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "trades");
    await expect(page.getByTestId("trades-loading")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("trades-empty")).toHaveCount(0);
    await shot(page, "s07-feed-loading");
    release();
    await expect(page.getByTestId("trades-empty")).toBeVisible({ timeout: 10_000 });
  });

  test("错误态：显示失败与重试，恢复后回到空态", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    const failTrades = async (route: import("@playwright/test").Route) =>
      route.fulfill({ status: 500, json: { detail: "mock trades 500" } });
    await page.route("**/api/trading/trades**", failTrades);
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "trades");

    const error = page.getByTestId("trades-error");
    await expect(error).toBeVisible({ timeout: 15_000 });
    await expect(error).toContainText("成交加载失败");
    await expect(page.getByTestId("trades-retry")).toBeVisible();
    await shot(page, "s07-feed-error");

    await page.unroute("**/api/trading/trades**", failTrades);
    await page.getByTestId("trades-retry").click();
    await expect(page.getByTestId("trades-empty")).toContainText("暂无成交", { timeout: 10_000 });
  });
});
