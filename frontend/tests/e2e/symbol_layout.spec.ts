/** E2E：详情页布局——图表卡与右侧买卖卡底部对齐（真实 Chromium/CDP 测量）。
 *
 *  验证高度链：
 *  - `.symbol-grid { align-items: stretch }`：chart-card 与 side-rail 同一行等高；
 *  - K 线：`.kline-wrap`（flex:1）→ `.kline-chart-stage`（flex:1/min-height:0）
 *    → `.kline-dom`（height:100%）填满卡片；
 *  - 分时：`.ts-wrap` 既有 flex/100% 继续填满。
 *
 *  断言 chart-card 与 side-rail 的 boundingBox.bottom 差 < 2px（两种模式都测），
 *  并校验绘图区确实填满可用高度、不超出卡片。行情/bars 全部 mock，不依赖真实行情。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount } from "./e2e_helpers";

interface KlineBar {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
}

const DAY_BARS: KlineBar[] = Array.from({ length: 4 }, (_, index) => ({
  ts: `2026-11-${14 + index}T00:00:00`,
  open: 3000 + index,
  high: 3010 + index,
  low: 2990 + index,
  close: 3005 + index,
  volume: 1000,
  open_interest: 5000,
}));

const MINUTE_BARS: KlineBar[] = Array.from({ length: 120 }, (_, index) => {
  const hour = 9 + Math.floor(index / 60);
  const minute = index % 60;
  const pad = (value: number) => String(value).padStart(2, "0");
  return {
    ts: `2026-11-18T${pad(hour)}:${pad(minute)}:00`,
    open: 3000 + index,
    high: 3002 + index,
    low: 2998 + index,
    close: 3000 + index,
    volume: 10,
    open_interest: 5000,
  };
});

/** 覆盖 installMock 的空 bars：K 线/分时都需要数据才渲染绘图区。 */
async function installBarsMock(page: Page): Promise<void> {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    const interval = url.searchParams.get("interval") ?? "day";
    await route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval,
        bars: interval === "1m" ? MINUTE_BARS : DAY_BARS,
        source: "e2e",
      },
    });
  });
}

interface Boxes {
  card: DOMRect;
  rail: DOMRect;
  chart: DOMRect | null;
}

function readBoxes(page: Page, chartSelector: string): Promise<Boxes> {
  return page.evaluate((selector) => {
    const card = document.querySelector(".chart-card");
    const rail = document.querySelector(".side-rail");
    if (!card || !rail) throw new Error("chart-card/side-rail 不存在");
    const chart = document.querySelector(selector);
    return {
      card: card.getBoundingClientRect().toJSON() as DOMRect,
      rail: rail.getBoundingClientRect().toJSON() as DOMRect,
      chart: chart ? (chart.getBoundingClientRect().toJSON() as DOMRect) : null,
    };
  }, chartSelector);
}

/** 等两帧：让 grid stretch / flex 高度链与 ResizeObserver 生效后再测。 */
async function settle(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
      }),
  );
}

async function expectAligned(page: Page, chartSelector: string): Promise<Boxes> {
  await expect
    .poll(
      async () => {
        const boxes = await readBoxes(page, chartSelector);
        return Math.abs(boxes.card.bottom - boxes.rail.bottom);
      },
      { timeout: 10_000, message: "chart-card 与 side-rail 底部应对齐（<2px）" },
    )
    .toBeLessThan(2);
  await settle(page);
  const boxes = await readBoxes(page, chartSelector);
  // 证据：line reporter 会打印，便于验收记录具体像素差与绘图区高度。
  console.log(
    `[layout] ${chartSelector} bottomDiff=${Math.abs(boxes.card.bottom - boxes.rail.bottom).toFixed(2)}px ` +
      `cardH=${boxes.card.height.toFixed(1)}px chartH=${boxes.chart?.height.toFixed(1) ?? "n/a"}px`,
  );
  return boxes;
}

test.describe("详情页布局：图表卡与右侧卡底部对齐", () => {
  test("K 线与分时模式下 chart-card/side-rail 底部差 <2px 且绘图区填满", async ({ page }) => {
    test.setTimeout(90_000);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    const state = defaultMockState([mockAccount(101, "E2E-LAYOUT", true)]);
    await installMock(page, state);
    await installBarsMock(page);

    await page.goto("/market/rb");
    await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
    await expect(page.locator(".kline-dom canvas").first()).toBeVisible({ timeout: 20_000 });

    // ---- K 线模式 ----
    const klineBoxes = await expectAligned(page, ".kline-dom");
    expect(klineBoxes.chart).not.toBeNull();
    // 卡片必须与右栏对齐；绘图区不能为 0，也不能超出卡片。
    // 不强制 >460：隔离栈右栏高度与真实账号面板不同，绘图区高度随右栏变化。
    expect(klineBoxes.chart!.height).toBeGreaterThan(300);
    expect(klineBoxes.chart!.bottom).toBeLessThanOrEqual(klineBoxes.card.bottom);

    const shotDir = process.env.E2E_SHOT_DIR ?? "";
    if (shotDir) {
      await page.screenshot({ path: `${shotDir}/symbol-layout-kline.png`, fullPage: true });
    }

    // ---- 分时模式 ----
    await page.getByRole("button", { name: "分时", exact: true }).click();
    await expect(page.locator(".chart-card")).toBeVisible();
    await settle(page);
    const tsBoxes = await expectAligned(page, ".ts-wrap");
    expect(tsBoxes.chart).not.toBeNull();
    expect(tsBoxes.chart!.height).toBeGreaterThan(300);
    expect(tsBoxes.chart!.bottom).toBeLessThanOrEqual(tsBoxes.card.bottom);

    if (shotDir) {
      await page.screenshot({ path: `${shotDir}/symbol-layout-timeshare.png`, fullPage: true });
    }

    expect(pageErrors).toEqual([]);
  });
});
