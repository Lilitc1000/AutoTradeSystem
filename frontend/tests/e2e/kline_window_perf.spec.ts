/** E2E：详情页 K 线在 20k 历史下的交互性能（窗口装载/悬停/缩放/切周期/末根实时）。
 *
 *  只验证性能行为：
 *  - 初始只装载可视窗口（1000 根），滚动时才向前扩页（详情页有 loadOlder，可超过 2000）；
 *  - 悬停 OHLC 立即跟随（data-hover-index 变化，不重置图表）；
 *  - 缩放触发向前分页时窗口按页增长，不一次性装载 20k；
 *  - 切周期才重置窗口；
 *  - SSE 末根（md.bar）仍能实时追加到末根（fake EventSource 注入）。
 *
 *  bars 用 page.route mock 20k 日线（不依赖真实行情数据）。
 */
import { expect, test, type Page } from "@playwright/test";
import { installMock, login, mockAccount, defaultMockState } from "./e2e_helpers";
import { KLINE_WINDOW_BARS } from "../../src/lib/kline_window";

interface KlineBar {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
}

const DAY_MS = 86_400_000;
const BAR_COUNT = 20_000;
const START_MS = Date.UTC(1990, 0, 1);

function dayBars(count = BAR_COUNT): KlineBar[] {
  return Array.from({ length: count }, (_, index) => {
    const date = new Date(START_MS + index * DAY_MS);
    const pad = (value: number) => String(value).padStart(2, "0");
    const ts = `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}T00:00:00`;
    const close = 3000 + (index % 200);
    return {
      ts,
      open: close - 2,
      high: close + 5,
      low: close - 5,
      close,
      volume: 1000 + (index % 100),
      open_interest: 5000,
    };
  });
}

const BARS = dayBars();
const LAST_BAR = BARS[BARS.length - 1];
const NEXT_TS = (() => {
  const next = new Date(START_MS + BAR_COUNT * DAY_MS);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${next.getUTCFullYear()}-${pad(next.getUTCMonth() + 1)}-${pad(next.getUTCDate())}T00:00:00`;
})();

/** 可控 EventSource：页面内注入，测试通过 __emitSse 推送 md.bar 帧。 */
async function installFakeSse(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const scope = window as unknown as {
      EventSource?: unknown;
      __emitSse?: (message: unknown) => void;
    };
    class FakeEventSource {
      static instances: FakeEventSource[] = [];
      url: string;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      readyState = 1;
      constructor(url: string) {
        this.url = url;
        FakeEventSource.instances.push(this);
      }
      close(): void {}
    }
    scope.EventSource = FakeEventSource;
    scope.__emitSse = (message: unknown) => {
      for (const source of FakeEventSource.instances) {
        if (!source.url.includes("md.bar.rb")) continue;
        source.onmessage?.({ data: JSON.stringify(message) });
      }
    };
  });
}

function emitBar(page: Page, close: number, intervalMinutes: number): Promise<void> {
  return page.evaluate(
    (message) => {
      const scope = window as unknown as { __emitSse?: (data: unknown) => void };
      scope.__emitSse?.(message);
    },
    {
      channel: "md.bar.rb",
      payload: {
        symbol: "rb",
        interval_minutes: intervalMinutes,
        ts: NEXT_TS,
        open: String(LAST_BAR.close),
        high: String(close + 5),
        low: String(LAST_BAR.close - 5),
        close: String(close),
        volume: "9999",
        open_interest: "6000",
        final: true,
      },
    },
  );
}

/** 20k 日线：覆盖 installMock 的空 bars（后注册 handler 优先）。 */
async function installBarsMock(page: Page): Promise<void> {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    await route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "day",
        // 所有周期共用同一份 20k 数据：性能断言只关心窗口规模。
        bars: BARS,
        source: "e2e",
      },
    });
  });
}

function windowBarsOf(page: Page): Promise<number> {
  return page
    .locator(".kline-dom")
    .getAttribute("data-window-bars")
    .then((value) => Number(value ?? -1));
}

test.describe("详情页 K 线 20k 历史交互", () => {
  test("只装载可视窗口；hover/缩放/切周期不卡；末根仍实时", async ({ page }) => {
    test.setTimeout(90_000);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await installFakeSse(page);
    await login(page);
    await installMock(page, defaultMockState([mockAccount(101, "E2E-KLINE-A", true)]));
    await installBarsMock(page);

    await page.goto("/market/rb");
    const chart = page.locator(".kline-dom");
    await expect(chart.locator("canvas").first()).toBeVisible({ timeout: 20_000 });
    await expect(chart).toHaveAttribute("data-window-bars", String(KLINE_WINDOW_BARS));
    await expect(chart).toHaveAttribute("data-window-start", String(BAR_COUNT - KLINE_WINDOW_BARS));

    // 悬停：dataIndex 立即跟随，OHLC 从「末根」切到悬停根（不触发整图重载）
    const ohlc = page.locator(".ohlc-row");
    const beforeHover = (await ohlc.textContent()) ?? "";
    const box = await chart.boundingBox();
    expect(box).not.toBeNull();
    await page.mouse.move(box!.x + box!.width * 0.55, box!.y + box!.height * 0.45);
    await expect
      .poll(async () => Number((await chart.getAttribute("data-hover-index")) ?? -1), {
        timeout: 2_000,
      })
      .toBeGreaterThanOrEqual(0);
    await expect.poll(async () => (await ohlc.textContent()) ?? "", { timeout: 2_000 }).not.toBe(beforeHover);

    // 缩放 + 向左拖动到最左：触发向前分页（窗口按页增长，不一次装载 20k）
    const initialStart = Number((await chart.getAttribute("data-window-start")) ?? -1);
    // 缩小（显示更多根）后向右拖动内容 = 查看更早数据，直到视窗贴住窗口最左，
    // klinecharts 才会回调 getBars({type:"forward"}) 分页加载。
    await page.mouse.move(box!.x + box!.width * 0.5, box!.y + box!.height * 0.5);
    await page.mouse.wheel(0, -2400);
    const pan = async (fromRatio: number, toRatio: number) => {
      await page.mouse.move(box!.x + box!.width * fromRatio, box!.y + box!.height * 0.5);
      await page.mouse.down();
      await page.mouse.move(box!.x + box!.width * toRatio, box!.y + box!.height * 0.5, {
        steps: 12,
      });
      await page.mouse.up();
      await page.waitForTimeout(30);
    };
    for (let attempt = 0; attempt < 40; attempt += 1) {
      await pan(0.2, 0.85);
      const start = Number((await chart.getAttribute("data-window-start")) ?? -1);
      if (start < initialStart) break;
    }
    await expect
      .poll(async () => Number((await chart.getAttribute("data-window-start")) ?? -1), {
        timeout: 5_000,
      })
      .toBeLessThan(initialStart);
    expect(await windowBarsOf(page)).toBeGreaterThan(KLINE_WINDOW_BARS);
    expect(await windowBarsOf(page)).toBeLessThanOrEqual(BAR_COUNT);
    await expect(chart.locator("canvas").first()).toBeVisible();

    // 切周期：窗口按新周期重置，不残留上一周期数据
    await page.getByRole("button", { name: "5分", exact: true }).click();
    await expect(chart).toHaveAttribute("data-interval", "5m", { timeout: 5_000 });
    await expect.poll(() => windowBarsOf(page), { timeout: 5_000 }).toBe(KLINE_WINDOW_BARS);

    // 末根实时：fake SSE 推一根当前周期（5m）的 md.bar → 末根追加（窗口 +1）
    const liveClose = LAST_BAR.close + 123;
    await page.mouse.move(0, 0); // 移出图表：OHLC 回到末根
    await emitBar(page, liveClose, 5);
    await expect.poll(() => windowBarsOf(page), { timeout: 5_000 }).toBe(KLINE_WINDOW_BARS + 1);
    await expect(ohlc).toContainText(`收${liveClose.toFixed(2)}`);

    expect(pageErrors).toEqual([]);
  });
});
