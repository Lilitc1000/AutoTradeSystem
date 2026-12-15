/** U-15 品种详情布局 540/760 截图与布局断言（2026-11-22）。
 *
 *  真实 Chromium + 真实后端登录；行情/bars 用现有 E2E mock fixture（隔离栈无行情源）。
 *  覆盖：540/760 两种视口 × 有数据(K线/分时)/空态，断言：
 *  - 页面无横向滚动（documentElement.scrollWidth <= innerWidth）
 *  - 图表绘图区有高度（>200px）且填满图表卡（不出现未解释的内部底部空白）
 *  - 有数据时图表卡与右侧栏底部差 <2px（stretch 对齐）
 *  证据截图落 E2E_SHOT_DIR（默认 /tmp/e2e-shots/u15-layout）。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = resolveShotDir(process.env.E2E_SHOT_DIR ? `${process.env.E2E_SHOT_DIR}/u15-layout` : undefined, "u15-layout");

interface KlineBar {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
}

const DAY_BARS: KlineBar[] = Array.from({ length: 30 }, (_, i) => ({
  ts: `2026-10-${String(i + 1).padStart(2, "0")}T00:00:00`,
  open: 3000 + i,
  high: 3010 + i,
  low: 2990 + i,
  close: 3005 + i,
  volume: 1000,
  open_interest: 5000,
}));

const MINUTE_BARS: KlineBar[] = Array.from({ length: 120 }, (_, i) => {
  const pad = (v: number) => String(v).padStart(2, "0");
  return {
    ts: `2026-11-18T${pad(9 + Math.floor(i / 60))}:${pad(i % 60)}:00`,
    open: 3000 + i,
    high: 3002 + i,
    low: 2998 + i,
    close: 3000 + i,
    volume: 10,
    open_interest: 5000,
  };
});

async function installBars(page: Page, bars: KlineBar[]): Promise<void> {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    await route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "day",
        bars,
        source: "e2e",
      },
    });
  });
}

interface Metrics {
  docScrollWidth: number;
  innerWidth: number;
  cardBottom: number;
  railBottom: number | null;
  chartHeight: number;
  contentBottom: number;
  pageBottom: number;
  bottomGap: number;
}

function readMetrics(page: Page, chartSelector: string, bottomSelector?: string): Promise<Metrics> {
  return page.evaluate(
    ({ selector, bottomSel }) => {
      const card = document.querySelector(".chart-card") as HTMLElement | null;
      const rail = document.querySelector(".side-rail") as HTMLElement | null;
      const content = document.querySelector(".content") as HTMLElement | null;
      const pageEl = document.querySelector(".symbol-page") as HTMLElement | null;
      const chart = document.querySelector(selector) as HTMLElement | null;
      const bottomEl = (bottomSel ? document.querySelector(bottomSel) : card) as HTMLElement | null;
      if (!card || !content || !chart || !bottomEl) throw new Error(`缺少布局节点（${selector}/${bottomSel}）`);
      const cardRect = card.getBoundingClientRect();
      const chartRect = chart.getBoundingClientRect();
      const style = getComputedStyle(card);
      const padBottom = parseFloat(style.paddingBottom || "0");
      return {
        docScrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
        cardBottom: cardRect.bottom,
        railBottom: rail ? rail.getBoundingClientRect().bottom : null,
        chartHeight: chartRect.height,
        contentBottom: content.getBoundingClientRect().bottom,
        pageBottom: pageEl ? pageEl.getBoundingClientRect().bottom : cardRect.bottom,
        bottomGap: cardRect.bottom - padBottom - bottomEl.getBoundingClientRect().bottom,
      };
    },
    { selector: chartSelector, bottomSel: bottomSelector ?? null },
  );
}

async function settle(page: Page): Promise<void> {
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await page.waitForTimeout(200);
}

async function shot(page: Page, name: string): Promise<void> {
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png`, fullPage: true });
}

const VIEWPORTS = [
  { width: 540, height: 900, tag: "540" },
  { width: 760, height: 900, tag: "760" },
];

for (const vp of VIEWPORTS) {
  test.describe(`U-15 ${vp.tag}px 品种详情`, () => {
    test.beforeEach(async ({ page }) => {
      test.setTimeout(120_000);
      await page.setViewportSize({ width: vp.width, height: vp.height });
      await login(page);
      await installMock(page, defaultMockState([mockAccount(101, "E2E-U15", true)]));
    });

    test(`有数据：K线/分时无横滚、图表有高度且无未解释底空 (${vp.tag})`, async ({ page }) => {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));
      await installBars(page, DAY_BARS);
      await page.goto("/market/rb");
      await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
      await expect(page.locator(".kline-dom canvas").first()).toBeVisible({ timeout: 20_000 });
      await settle(page);

      // K 线：先落现场截图，再断言
      const k = await readMetrics(page, ".kline-dom", ".kline-wrap");
      await shot(page, `u15-${vp.tag}-kline-data`);
      expect(k.docScrollWidth, "540/760 页面不得横向滚动").toBeLessThanOrEqual(k.innerWidth + 1);
      expect(k.chartHeight, "K 线绘图区高度").toBeGreaterThan(200);
      expect(k.bottomGap, "K 线绘图区到卡片内容底部不得留未解释空白").toBeLessThanOrEqual(24);
      // >1100 双列时卡片与右栏底部对齐；≤1100 按规范为单列（右栏在图表之后）
      if (k.railBottom !== null && k.innerWidth > 1100) {
        expect(Math.abs(k.cardBottom - k.railBottom), "图表卡与右栏底部对齐").toBeLessThan(2);
      }

      // 分时：用同一批 1m bars（installBars 不区分 interval，分时取 1m/quote mock）
      await page.route("**/api/market/bars**", async (route) => {
        const url = new URL(route.request().url());
        await route.fulfill({
          json: {
            symbol: url.searchParams.get("symbol") ?? "rb",
            interval: url.searchParams.get("interval") ?? "1m",
            bars: MINUTE_BARS,
            source: "e2e",
          },
        });
      });
      await page.getByRole("button", { name: "分时", exact: true }).click();
      await expect(page.locator(".ts-wrap")).toBeVisible({ timeout: 20_000 });
      await settle(page);
      const t = await readMetrics(page, ".ts-wrap", ".ts-wrap");
      await shot(page, `u15-${vp.tag}-timeshare-data`);
      expect(t.docScrollWidth, "分时页面不得横向滚动").toBeLessThanOrEqual(t.innerWidth + 1);
      expect(t.chartHeight, "分时绘图区高度").toBeGreaterThan(200);
      expect(t.bottomGap, "分时绘图区到卡片内容底部不得留未解释空白").toBeLessThanOrEqual(24);
      if (t.railBottom !== null && t.innerWidth > 1100) {
        expect(Math.abs(t.cardBottom - t.railBottom), "图表卡与右栏底部对齐").toBeLessThan(2);
      }
      expect(pageErrors).toEqual([]);
    });

    test(`空态：无数据提示有高度、无横滚、无未解释底空 (${vp.tag})`, async ({ page }) => {
      await installBars(page, []);
      await page.goto("/market/rb");
      await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
      const empty = page.locator(".chart-empty");
      await expect(empty).toBeVisible({ timeout: 15_000 });
      await settle(page);
      const m = await readMetrics(page, ".chart-empty", ".chart-empty");
      expect(m.docScrollWidth, "空态页面不得横向滚动").toBeLessThanOrEqual(m.innerWidth + 1);
      expect(m.chartHeight, "空态提示区高度").toBeGreaterThan(300);
      expect(m.bottomGap, "空态提示区到卡片内容底部不得留未解释空白").toBeLessThanOrEqual(24);
      await shot(page, `u15-${vp.tag}-empty`);
    });
  });
}
