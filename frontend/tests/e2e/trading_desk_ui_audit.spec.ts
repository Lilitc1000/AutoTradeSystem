/** R-26 交易工作台真实浏览器视觉审计 fixture。
 *
 *  目的：给 ui 角色提供可逐张查看的 Chromium 截图，而不是只靠代码/断言猜视觉。
 *  运行入口：`bash scripts/test/ui_audit.sh`（输出到 backend/data/acceptance/<日期>/<任务>/）。
 *  数据：使用 e2e_helpers 的确定性 mock；只用于视觉/交互走查，不冒充真实交易数据。
 */
import { test, expect, type Page } from "@playwright/test";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { resolveShotDir } from "./shot_dir";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  mockProtectiveRow,
  openTradingDeskTab,
  type MockHandle,
} from "./e2e_helpers";

const SHOT_DIR = resolveShotDir(process.env.UI_SHOT_DIR, "trading-desk-ui");
const A = mockAccount(101, "E2E-UI-DESK", true);

/** 约 120 根连续日线（含目标成交 bar 2026-12-01），避免 5 根导致主图/指标空。
 *  目标 bar 后仍留 3 根，成交标记不会贴右边缘。 */
function buildDailyBars(): Array<{
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number;
}> {
  const bars: Array<{
    ts: string;
    open: number;
    high: number;
    low: number;
    close: number;
    volume: number;
    open_interest: number;
  }> = [];
  const end = Date.UTC(2026, 11, 4);
  for (let i = 0; i < 120; i += 1) {
    const day = new Date(end - (119 - i) * 86_400_000);
    const wave = Math.sin(i / 5) * 28 + Math.cos(i / 11) * 14;
    const drift = 2950 + i * 0.45;
    const open = Math.round(drift + wave);
    const close = Math.round(open + ((i % 4) - 1.5) * 4);
    bars.push({
      ts: day.toISOString().slice(0, 19),
      open,
      high: Math.max(open, close) + 6,
      low: Math.min(open, close) - 6,
      close,
      volume: 900 + (i % 17) * 30,
      open_interest: 1000,
    });
  }
  bars[116] = {
    ts: "2026-12-01T00:00:00",
    open: 2992,
    high: 3010,
    low: 2988,
    close: 3008,
    volume: 1500,
    open_interest: 1000,
  };
  return bars;
}

const BARS = buildDailyBars();

const TRADES = [
  { id: 201, order_pk: 1, quantity: "1", price: "2991", commission: "0", ts: "2026-12-01T09:00:10", account_id: 101, order_id: "ORD-201", instance_id: "manual", symbol: "rb", contract: "rb2701", direction: "LONG", offset: "OPEN", pnl: null },
  { id: 202, order_pk: 2, quantity: "1", price: "2999", commission: "0", ts: "2026-12-01T09:01:10", account_id: 101, order_id: "ORD-202", instance_id: "manual", symbol: "rb", contract: "rb2701", direction: "LONG", offset: "OPEN", pnl: null },
  { id: 203, order_pk: 3, quantity: "1", price: "3004", commission: "0", ts: "2026-12-01T09:01:50", account_id: 101, order_id: "ORD-203", instance_id: "manual", symbol: "rb", contract: "rb2701", direction: "SHORT", offset: "CLOSE", pnl: "120" },
  { id: 204, order_pk: 4, quantity: "1", price: "3008", commission: "0", ts: "2026-12-01T09:04:10", account_id: 101, order_id: "ORD-204", instance_id: "manual", symbol: "rb", contract: "rb2701", direction: "SHORT", offset: "CLOSE", pnl: "80" },
];

async function shot(page: Page, name: string, fullPage = true): Promise<void> {
  await page.screenshot({
    path: join(SHOT_DIR, `${name}.png`),
    fullPage,
    animations: "disabled",
  });
}

async function prepareDesk(page: Page): Promise<MockHandle> {
  await login(page);
  await page.waitForTimeout(800);
  const state = defaultMockState([A]);
  state.source = "BROKER";
  state.positionsByAccount[101] = [
    { contract: "rb2701", direction: "LONG", quantity: "2", float_pnl: "320" },
    { contract: "hc2701", direction: "SHORT", quantity: "1", float_pnl: "-80" },
  ];
  state.protectiveOrders = [
    mockProtectiveRow({ id: 1, account_id: 101, contract: "rb2701", kind: "STOP_LOSS", trigger_price: "2900", oco_group: "oco-ui" }),
    mockProtectiveRow({ id: 21, account_id: 101, contract: "rb2701", kind: "TAKE_PROFIT", trigger_price: "3100", oco_group: "oco-ui" }),
    mockProtectiveRow({ id: 22, account_id: 101, contract: "hc2701", kind: "STOP_LOSS", trigger_price: "3300", status: "FILLED", position_direction: "SHORT" }),
  ];
  const mock = await installMock(page, state);
  await page.route("**/api/market/bars**", (route) => {
    const url = new URL(route.request().url());
    return route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "day",
        bars: BARS,
        source: "e2e",
      },
    });
  });
  await page.route("**/api/trading/trades**", (route) => {
    const url = new URL(route.request().url());
    if (/^\/api\/trading\/trades\/\d+$/.test(url.pathname)) return route.fallback();
    return route.fulfill({ json: { trades: TRADES, total: TRADES.length, account_id: 101 } });
  });
  await page.goto("/dashboard");
  await expect(page.getByTestId("trading-desk-tabs")).toBeVisible();
  return mock;
}

test.describe.configure({ mode: "serial" });

test.describe("R-26 UI 审计截图", () => {
  test("工作台五 Tab 主视图", async ({ page }) => {
    await prepareDesk(page);
    await shot(page, "01-dashboard-positions-1440");

    await openTradingDeskTab(page, "trades");
    await expect(page.getByTestId("trade-ts").first()).toBeVisible();
    await shot(page, "02-dashboard-trades-1440");

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toHaveCount(3);
    // P1：统计口径不使用涨跌色——已平仓中性灰、失败红色；0 值中性灰。
    const metrics = page.getByTestId("protective-tab").locator(".metric-value");
    await expect(metrics.nth(2)).toHaveClass(/closed/);
    await expect(metrics.nth(2)).not.toHaveClass(/up/);
    await expect(metrics.nth(3)).toHaveClass(/zero/);
    await expect(metrics.nth(3)).not.toHaveClass(/down/);
    await shot(page, "03-protective-1440");
  });

  test("K 线抽屉与目标成交列表", async ({ page }) => {
    await prepareDesk(page);
    await openTradingDeskTab(page, "trades");
    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    // 定位目标 bar 后自动展开该 bar 成交并高亮目标，不依赖用户点标记。
    await expect(page.getByTestId("drawer-trade-row-202")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("drawer-trade-row-202")).toHaveClass(/targeted/);
    await expect(page.getByTestId("kline-drawer-trade-empty")).toHaveCount(0);
    await shot(page, "04-kline-drawer-1440");
  });

  test("窄屏工作台与抽屉", async ({ page }) => {
    await prepareDesk(page);
    await page.setViewportSize({ width: 760, height: 900 });
    await shot(page, "05-dashboard-positions-760");
    await openTradingDeskTab(page, "trades");
    await page.getByTestId("trade-kline-202").click();
    await expect(page.getByTestId("kline-drawer")).toBeVisible({ timeout: 15_000 });
    // 窄屏同样自动展开目标成交列表并高亮目标。
    await expect(page.getByTestId("drawer-trade-row-202")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("drawer-trade-row-202")).toHaveClass(/targeted/);
    await expect(page.getByTestId("kline-drawer-trade-empty")).toHaveCount(0);
    await shot(page, "06-kline-drawer-760");
  });

  test("OCO 组改价表单", async ({ page }) => {
    await prepareDesk(page);
    await openTradingDeskTab(page, "protective");
    const entry = page.getByTestId("protective-update-oco");
    await expect(entry).toHaveCount(1);
    await entry.click();
    await expect(page.getByTestId("protective-oco-stop")).toBeVisible();
    // 对象信息（P2）与当前值独立块：当前值在输入框下方且不重叠。
    await expect(page.getByTestId("protective-oco-target")).toContainText("rb2701");
    await expect(page.getByTestId("protective-oco-target")).toContainText("多头");
    // 等弹窗过渡结束后再量布局，避免测量到动画中的缩放尺寸。
    await page.waitForTimeout(300);
    const inputBox = await page.getByTestId("protective-oco-stop").boundingBox();
    const currentBox = await page.getByTestId("protective-oco-stop-current").boundingBox();
    expect(inputBox).not.toBeNull();
    expect(currentBox).not.toBeNull();
    expect(currentBox!.y).toBeGreaterThanOrEqual(inputBox!.y + inputBox!.height - 1);
    expect(currentBox!.width).toBeGreaterThanOrEqual(inputBox!.width - 1);
    await shot(page, "07-oco-modal-1440");
  });
});

test.afterAll(() => {
  writeFileSync(
    join(SHOT_DIR, "README.md"),
    [
      "# R-26 UI 真实浏览器审计截图",
      "",
      "由 `frontend/tests/e2e/trading_desk_ui_audit.spec.ts` 生成。",
      "Chromium 视口：主视图 1440×900，窄屏 760×900。",
      "数据为 e2e_helpers 确定性 mock，仅用于视觉/交互走查，不代表真实交易数据。",
      "",
      "截图：",
      "- 01-dashboard-positions-1440：工作台默认持仓 + 资金摘要",
      "- 02-dashboard-trades-1440：成交 Tab",
      "- 03-protective-1440：保护单 Tab + 统计",
      "- 04-kline-drawer-1440：K 线抽屉 + 目标成交列表",
      "- 05-dashboard-positions-760：窄屏工作台",
      "- 06-kline-drawer-760：窄屏 K 线抽屉",
      "- 07-oco-modal-1440：OCO 组改价表单",
      "",
      `目录：${SHOT_DIR}`,
    ].join("\n"),
  );
});
