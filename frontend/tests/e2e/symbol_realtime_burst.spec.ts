/** E2E：详情页夜盘高频行情 burst 不阻塞主线程（实时帧合并 + 诊断计数）。
 *
 *  验证行为：
 *  - 一次注入 ~3000 条 md.tick/md.bar 帧，SSE 回调只入队，主线程仍可交互；
 *  - 合并后只应用少量帧（applied ≪ received），丢弃计入 dropped；
 *  - final（day 定稿）在 burst 中不丢：K 线末根收价 = final close；
 *  - 分时图 tick 点被合并（tickPoints 远小于收到的 tick 帧数）；
 *  - `window.__ATS_MARKET_DIAG__` 暴露 received/applied/dropped/lastFlushMs/maxLag。
 *
 *  bars 用 page.route mock（day 2 根 + 1m 300 根），不依赖真实行情接口。
 */
import { expect, test, type Page } from "@playwright/test";
import { installMock, login, mockAccount, defaultMockState } from "./e2e_helpers";

interface KlineBar {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  open_interest: number | null;
}

const DAY_BARS: KlineBar[] = [
  {
    ts: "2026-11-16T00:00:00",
    open: 3000,
    high: 3010,
    low: 2990,
    close: 3005,
    volume: 1000,
    open_interest: 5000,
  },
  {
    ts: "2026-11-17T00:00:00",
    open: 3005,
    high: 3020,
    low: 3000,
    close: 3010,
    volume: 1100,
    open_interest: 5100,
  },
];
const DAY_FINAL_CLOSE = 3210;

/** 1m 历史：只为分时图提供 bars，tick 才是本用例要验证的实时通道。 */
const MINUTE_BARS: KlineBar[] = Array.from({ length: 300 }, (_, index) => {
  const hour = 9 + Math.floor(index / 60);
  const minute = index % 60;
  const pad = (value: number) => String(value).padStart(2, "0");
  return {
    ts: `2026-11-18T${pad(hour)}:${pad(minute)}:00`,
    open: 3000 + index,
    high: 3000 + index + 2,
    low: 3000 + index - 2,
    close: 3000 + index,
    volume: 10,
    open_interest: 5000,
  };
});

/** 可控 EventSource：按频道名把帧推给对应订阅连接。 */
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
      const channel = (message as { channel?: string }).channel ?? "";
      for (const source of FakeEventSource.instances) {
        if (!channel || !source.url.includes(channel)) continue;
        source.onmessage?.({ data: JSON.stringify(message) });
      }
    };
  });
}

/** 一次注入约 3000 帧：day forming×1000 + day final + 1m forming×1000 + tick×1000。 */
async function burst(page: Page): Promise<void> {
  await page.evaluate((finalClose) => {
    const scope = window as unknown as { __emitSse?: (message: unknown) => void };
    const emit = scope.__emitSse;
    if (!emit) throw new Error("__emitSse 未注入");
    const dayPayload = {
      symbol: "rb",
      interval_minutes: 1440,
      ts: "2026-11-18T00:00:00",
      open: "3010",
      high: "3220",
      low: "3010",
      volume: "1200",
      open_interest: "5200",
    };
    for (let index = 0; index < 1000; index += 1) {
      emit({
        channel: "md.bar.rb",
        payload: {
          ...dayPayload,
          close: String(3011 + (index % 7)),
          final: false,
        },
      });
    }
    emit({
      channel: "md.bar.rb",
      payload: { ...dayPayload, close: String(finalClose), final: true },
    });
    for (let index = 0; index < 1000; index += 1) {
      emit({
        channel: "md.bar.rb",
        payload: {
          symbol: "rb",
          interval_minutes: 1,
          ts: "2026-11-18T10:40:00",
          open: "3000",
          high: "3005",
          low: "2995",
          close: String(3001 + (index % 5)),
          volume: "10",
          open_interest: "100",
          final: false,
        },
      });
    }
    // tick 用当前时间（不会被 REST 水位判旧拒绝）：合并队列保留最后一帧。
    const base = Date.now();
    for (let index = 0; index < 1000; index += 1) {
      emit({
        channel: "md.tick.rb",
        payload: {
          symbol: "rb",
          contract: "rb2701",
          ts: new Date(base + index).toISOString(),
          last: String(3000 + index),
          avg: "3000",
          volume: String(100 + index),
          source: "ctp",
          quality: "executable",
          environment: "LIVE",
          live: true,
        },
      });
    }
  }, DAY_FINAL_CLOSE);
}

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

test.describe("详情页夜盘行情 burst", () => {
  test("3000 帧一次灌入：只合并应用少量帧，final 不丢，交互不阻塞", async ({ page }) => {
    test.setTimeout(90_000);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await installFakeSse(page);
    await login(page);
    await installMock(page, defaultMockState([mockAccount(101, "E2E-BURST-A", true)]));
    await installBarsMock(page);

    await page.goto("/market/rb");
    const chart = page.locator(".kline-dom");
    await expect(chart.locator("canvas").first()).toBeVisible({ timeout: 20_000 });

    await burst(page);

    // 等 flush 至少应用一帧（rAF / 100ms 定时器）。
    await expect
      .poll(
        async () =>
          page.evaluate(
            () =>
              (
                window as unknown as {
                  __ATS_MARKET_DIAG__?: { applied: number };
                }
              ).__ATS_MARKET_DIAG__?.applied ?? 0,
          ),
        { timeout: 10_000 },
      )
      .toBeGreaterThanOrEqual(1);

    const diag = await page.evaluate(() => {
      const value = (
        window as unknown as {
          __ATS_MARKET_DIAG__?: {
            received: number;
            applied: number;
            dropped: number;
            lastFlushMs: number;
            maxLag: number;
          };
        }
      ).__ATS_MARKET_DIAG__;
      return value ? { ...value } : null;
    });
    expect(diag).not.toBeNull();
    expect(diag!.received).toBeGreaterThanOrEqual(3000);
    expect(diag!.applied).toBeLessThanOrEqual(10);
    expect(diag!.dropped).toBeGreaterThanOrEqual(2000);
    expect(diag!.lastFlushMs).toBeGreaterThanOrEqual(0);
    expect(diag!.maxLag).toBeGreaterThanOrEqual(0);

    // final 不丢：day 末根收价必须是最后一帧 final 的值（forming 不得覆盖）。
    const ohlc = page.locator(".ohlc-row");
    await expect(ohlc).toContainText(`收${DAY_FINAL_CLOSE.toFixed(2)}`, { timeout: 5_000 });

    // 主线程仍可交互：立即切分时（点击不应被 burst 阻塞）。
    await page.getByRole("button", { name: "分时", exact: true }).click();
    await expect(page.locator(".ts-wrap")).toBeVisible({ timeout: 5_000 });
    // 1000 条 tick 已合并（合并结果由 diag.applied 断言），分时点不应按帧数膨胀。
    expect(Number((await page.getByTestId("timeshare-chart").getAttribute("data-tick-points")) ?? 0)).toBeLessThanOrEqual(10);

    // 切回 K 线，切周期（5m 不在白名单时走 REST）仍正常。
    await page.getByRole("button", { name: "K线", exact: true }).click();
    await expect(chart.locator("canvas").first()).toBeVisible({ timeout: 5_000 });
    await page.getByRole("button", { name: "5分", exact: true }).click();
    await expect(chart).toHaveAttribute("data-interval", "5m", { timeout: 5_000 });

    expect(pageErrors).toEqual([]);
  });
});
