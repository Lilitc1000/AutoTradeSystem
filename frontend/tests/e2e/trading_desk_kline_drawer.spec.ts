/** R-26 工作台 K 线抽屉：
 *  - 点成交行 K 线图标打开抽屉，URL 不变、不产生 history；
 *  - 同 (contract, bar_ts) 多成交聚合为一个标记；点标记弹出该 bar 成交列表并高亮目标；
 *  - 关闭抽屉保留成交 Tab 与目标行高亮；
 *  - R-12：抽屉保护线只读（无可拖点），尝试拖拽零 PATCH。
 */
import { expect, test, type Page } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  mockProtectiveRow,
  openTradingDeskTab,
  type MockHandle,
} from "./e2e_helpers";

const A = mockAccount(101, "E2E-DESK-KLINE", true);

const BARS_1M = [
  { ts: "2026-12-01T09:00:00", open: 2990, high: 2995, low: 2988, close: 2992, volume: 20, open_interest: 100 },
  { ts: "2026-12-01T09:01:00", open: 2992, high: 3000, low: 2990, close: 2998, volume: 30, open_interest: 100 },
  { ts: "2026-12-01T09:02:00", open: 2998, high: 3005, low: 2996, close: 3004, volume: 25, open_interest: 100 },
];

const TRADES = [
  {
    id: 201,
    order_pk: 1,
    quantity: "1",
    price: "2991",
    commission: "0",
    ts: "2026-12-01T09:00:10",
    account_id: 101,
    order_id: "ORD-201",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  },
  {
    id: 202,
    order_pk: 2,
    quantity: "1",
    price: "2999",
    commission: "0",
    ts: "2026-12-01T09:01:10",
    account_id: 101,
    order_id: "ORD-202",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    pnl: null,
  },
  {
    id: 203,
    order_pk: 3,
    quantity: "1",
    price: "3004",
    commission: "0",
    ts: "2026-12-01T09:01:50",
    account_id: 101,
    order_id: "ORD-203",
    instance_id: "manual",
    symbol: "rb",
    contract: "rb2701",
    direction: "SHORT",
    offset: "CLOSE",
    pnl: "120",
  },
];

async function prepare(page: Page): Promise<MockHandle> {
  await login(page);
  await page.waitForTimeout(800);
  const state = defaultMockState([A]);
  state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "1" }];
  state.protectiveOrders = [
    // 触发价落在 bars 价格区间内，便于抽屉内定位只读保护线锚点。
    mockProtectiveRow({
      id: 7,
      account_id: 101,
      contract: "rb2701",
      trigger_price: "2995",
      status: "ARMED",
    }),
  ];
  const mock = await installMock(page, state);
  await page.route("**/api/trading/trades**", async (route) => {
    const url = new URL(route.request().url());
    if (/^\/api\/trading\/trades\/\d+$/.test(url.pathname)) return route.fallback();
    return route.fulfill({ json: { trades: TRADES, total: TRADES.length, account_id: 101 } });
  });
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    return route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "1m",
        bars: BARS_1M,
        source: "e2e",
      },
    });
  });
  await page.route("**/api/market/intervals**", async (route) => {
    return route.fulfill({
      json: {
        intervals: [
          { key: "1m", minutes: 1 },
          { key: "5m", minutes: 5 },
          { key: "15m", minutes: 15 },
          { key: "30m", minutes: 30 },
          { key: "60m", minutes: 60 },
          { key: "4h", minutes: 240 },
          { key: "day", minutes: 1440 },
        ],
      },
    });
  });
  await page.goto("/dashboard");
  await openTradingDeskTab(page, "trades");
  return mock;
}

/** 从 `id:x,y;...` 数据集解析目标线锚点（坐标相对 `.kline-dom`）。 */
function parsePoint(raw: string, id: number): { x: number; y: number } | null {
  const match = new RegExp(`${id}:(\\d+),(\\d+)`).exec(raw);
  return match ? { x: Number(match[1]), y: Number(match[2]) } : null;
}

test.describe("R-26 K 线抽屉", () => {
  test("打开抽屉不改变 URL；同 bar 成交聚合；关闭保留 Tab 与行高亮", async ({ page }) => {
    await prepare(page);
    const urlBefore = page.url();

    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    expect(page.url()).toBe(urlBefore);
    await expect(page).toHaveURL(/\/dashboard/);

    // 09:00 一笔（201）；09:01 两笔（202/203）聚合 → 两个标记。
    await expect(page.locator('[data-testid^="kline-trade-marker-"]')).toHaveCount(2);

    // K 线抽屉高度链：stage/canvas 必须有实际高度（不得塌陷为 0）。
    const stage = page.getByTestId("kline-drawer").locator(".kline-chart-stage");
    await expect
      .poll(async () => stage.evaluate((el) => el.clientHeight), { timeout: 15_000 })
      .toBeGreaterThan(0);
    const canvas = stage.locator("canvas").first();
    await expect
      .poll(async () => canvas.evaluate((el) => el.clientHeight), { timeout: 15_000 })
      .toBeGreaterThan(0);

    await page.getByTestId("kline-drawer-close").click();
    await expect(page.getByTestId("kline-drawer")).toHaveCount(0);
    expect(page.url()).toBe(urlBefore);
    await expect(page.getByTestId("desk-tab-trades")).toHaveAttribute("aria-selected", "true");
    // 目标行高亮保留（关闭抽屉不清除），且必须是可见样式而非只有 class。
    const highlighted = page.locator("tr.trade-row-highlight");
    await expect(highlighted).toHaveCount(1);
    const highlightStyle = await highlighted.locator("td").first().evaluate((el) => {
      const style = getComputedStyle(el);
      return { background: style.backgroundColor, shadow: style.boxShadow };
    });
    expect(highlightStyle.background).not.toBe("rgba(0, 0, 0, 0)");
    expect(highlightStyle.shadow).not.toBe("none");
  });

  test("同 (contract, bar_ts) 多成交聚合为一个标记，点开列表高亮目标成交", async ({ page }) => {
    await prepare(page);

    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    // 09:00 / 09:01（两笔聚合）/ 缺失 09:02 → 两个标记。
    await expect(page.locator('[data-testid^="kline-trade-marker-"]')).toHaveCount(2);

    const aggregated = page.getByTestId("kline-trade-marker-202");
    await expect(aggregated).toBeVisible();
    await aggregated.click();
    await expect(page.getByTestId("drawer-trade-row-202")).toBeVisible();
    await expect(page.getByTestId("drawer-trade-row-203")).toBeVisible();
    await expect(page.getByTestId("drawer-trade-row-202")).toHaveClass(/targeted/);
  });

  test("周期与详情页共享：详情选 4时 → 抽屉沿用；抽屉切 15分 → 切成交/刷新/详情页保持", async ({
    page,
  }) => {
    await prepare(page);
    const intervalKey = "ats.market.interval.v1";

    // 详情页选择 4时，写入共享 localStorage。
    await page.goto("/market/rb");
    await expect(page.getByTestId("symbol-interval-4h")).toBeVisible({ timeout: 15_000 });
    await page.getByTestId("symbol-interval-4h").click();
    await expect
      .poll(() => page.evaluate((key) => localStorage.getItem(key), intervalKey))
      .toBe("4h");

    // 工作台抽屉打开即沿用 4时，而不是重置成抽屉默认周期。
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "trades");
    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("kline-drawer-interval-4h")).toHaveClass(/active/);

    // 抽屉切周期：持久化，抽屉内 active 立即切换。
    await page.getByTestId("kline-drawer-interval-15m").click();
    await expect(page.getByTestId("kline-drawer-interval-15m")).toHaveClass(/active/);
    await expect
      .poll(() => page.evaluate((key) => localStorage.getItem(key), intervalKey))
      .toBe("15m");

    // 切目标成交不重置周期。
    await page.getByTestId("kline-drawer-close").click();
    await page.getByTestId("trade-kline-203").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("kline-drawer-interval-15m")).toHaveClass(/active/);

    // 整页刷新后仍保持（localStorage）。
    await page.reload();
    await openTradingDeskTab(page, "trades");
    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("kline-drawer-interval-15m")).toHaveClass(/active/);

    // 回到详情页：同一共享周期。
    await page.goto("/market/rb");
    await expect(page.getByTestId("symbol-interval-15m")).toHaveClass(/active/);
  });

  test("后端周期为子集时详情与抽屉按钮一致（共享可用集合）", async ({ page }) => {
    await prepare(page);
    // 后注册优先：本次 /intervals 只返回 1m/30m，不含 day/4h。
    await page.route("**/api/market/intervals**", async (route) => {
      return route.fulfill({
        json: {
          intervals: [
            { key: "1m", minutes: 1 },
            { key: "30m", minutes: 30 },
          ],
        },
      });
    });

    await page.goto("/market/rb");
    await expect(page.getByTestId("symbol-interval-1m")).toBeVisible({ timeout: 15_000 });
    const detailLabels = await page.locator(".period-chips button").allTextContents();
    expect(detailLabels).toEqual(["1分", "30分"]);
    // 初始共享 day 不在后端子集 → 回退首个可用周期，而不是末项。
    await expect(page.getByTestId("symbol-interval-1m")).toHaveClass(/active/);
    await page.getByTestId("symbol-interval-30m").click();

    // SPA 导航到工作台（不整页刷新），共享可用集合继续生效。
    await page.getByRole("link", { name: "交易工作台" }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    await page.getByTestId("desk-tab-trades").click();
    await expect(page.getByTestId("desk-tab-trades")).toHaveAttribute("aria-selected", "true");
    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("kline-drawer-interval-30m")).toHaveClass(/active/);

    const drawerLabels = await page.locator(".interval-bar .interval-btn").allTextContents();
    expect(drawerLabels).toEqual(detailLabels);
    // 抽屉不得出现 DEFAULT 中多出来的周期。
    await expect(page.getByTestId("kline-drawer-interval-4h")).toHaveCount(0);
    await expect(page.getByTestId("kline-drawer-interval-day")).toHaveCount(0);
  });

  test("抽屉保护线只读：无可拖点、拖拽零 PATCH", async ({ page }) => {
    const mock = await prepare(page);
    await page.getByTestId("trade-kline-202").click();
    const drawer = page.getByTestId("kline-drawer");
    await expect(drawer).toBeVisible({ timeout: 15_000 });

    const dom = drawer.locator(".kline-dom");
    await expect(dom).toHaveAttribute("data-protective-lines", "1", { timeout: 15_000 });
    // 只读线只出现在 readonly 锚点集合，可拖点集合为空。
    await expect(dom).toHaveAttribute("data-protective-readonly-points", /(^|;)7:/, {
      timeout: 15_000,
    });
    await expect(dom).toHaveAttribute("data-protective-points", "");

    // 尝试拖动只读锚点：锁定的 overlay 不触发拖线事件 → 不弹确认、零 PATCH。
    const raw = (await dom.getAttribute("data-protective-readonly-points")) ?? "";
    const point = parsePoint(raw, 7);
    expect(point).not.toBeNull();
    const box = await dom.boundingBox();
    expect(box).not.toBeNull();
    const x = box!.x + point!.x;
    const y = box!.y + point!.y;
    await page.mouse.move(x, y);
    await page.waitForTimeout(100);
    await page.mouse.down();
    await page.mouse.move(x, y + 18, { steps: 12 });
    await page.mouse.up();
    await page.waitForTimeout(300);

    expect(mock.state.protectivePatchCalls).toEqual([]);
    expect(mock.state.ocoPatchCalls).toEqual([]);
    await expect(page.getByTestId("protective-drag-confirm-modal")).toHaveCount(0);
  });
});
