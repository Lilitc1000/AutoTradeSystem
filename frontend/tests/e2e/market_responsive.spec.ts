/** 行情列表响应性回归（E2E）：加载慢 / 高频 tick 时点击与滚动不得被阻塞。
 *
 *  - instruments 慢请求期间只有首次无数据才显示骨架，数据到达后卡片可点；
 *  - 用浏览器内 FakeEventSource 以 ≈250 msg/s 灌入 tick（模拟 86 品种盘中），
 *    列表合并更新期间点击仍应立即进入详情；
 *  - 滚动到列表底部品种再点击，验证长列表 + 高频更新下滚动/点击不阻塞。
 *
 * 只 mock 行情接口，登录/账号仍走 E2E 真实链路；不做任何交易写操作。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

/** 40 个品种覆盖多个板块（列表需要跨组渲染 + 2 条批量 SSE 连接）。 */
const INSTRUMENTS: Array<{ symbol: string; name: string; exchange: string }> = [
  { symbol: "au", name: "黄金", exchange: "SHFE" },
  { symbol: "ag", name: "白银", exchange: "SHFE" },
  { symbol: "cu", name: "铜", exchange: "SHFE" },
  { symbol: "al", name: "铝", exchange: "SHFE" },
  { symbol: "zn", name: "锌", exchange: "SHFE" },
  { symbol: "pb", name: "铅", exchange: "SHFE" },
  { symbol: "ni", name: "镍", exchange: "SHFE" },
  { symbol: "sn", name: "锡", exchange: "SHFE" },
  { symbol: "rb", name: "螺纹钢", exchange: "SHFE" },
  { symbol: "hc", name: "热卷", exchange: "SHFE" },
  { symbol: "ss", name: "不锈钢", exchange: "SHFE" },
  { symbol: "i", name: "铁矿石", exchange: "DCE" },
  { symbol: "j", name: "焦炭", exchange: "DCE" },
  { symbol: "jm", name: "焦煤", exchange: "DCE" },
  { symbol: "sf", name: "硅铁", exchange: "CZCE" },
  { symbol: "sm", name: "锰硅", exchange: "CZCE" },
  { symbol: "sc", name: "原油", exchange: "INE" },
  { symbol: "fu", name: "燃料油", exchange: "SHFE" },
  { symbol: "bu", name: "沥青", exchange: "SHFE" },
  { symbol: "pg", name: "液化气", exchange: "DCE" },
  { symbol: "ru", name: "橡胶", exchange: "SHFE" },
  { symbol: "l", name: "塑料", exchange: "DCE" },
  { symbol: "v", name: "PVC", exchange: "DCE" },
  { symbol: "pp", name: "聚丙烯", exchange: "DCE" },
  { symbol: "eg", name: "乙二醇", exchange: "DCE" },
  { symbol: "eb", name: "苯乙烯", exchange: "DCE" },
  { symbol: "ta", name: "PTA", exchange: "CZCE" },
  { symbol: "ma", name: "甲醇", exchange: "CZCE" },
  { symbol: "ur", name: "尿素", exchange: "CZCE" },
  { symbol: "sa", name: "纯碱", exchange: "CZCE" },
  { symbol: "fg", name: "玻璃", exchange: "CZCE" },
  { symbol: "sp", name: "纸浆", exchange: "SHFE" },
  { symbol: "a", name: "豆一", exchange: "DCE" },
  { symbol: "m", name: "豆粕", exchange: "DCE" },
  { symbol: "y", name: "豆油", exchange: "DCE" },
  { symbol: "p", name: "棕榈油", exchange: "DCE" },
  { symbol: "c", name: "玉米", exchange: "DCE" },
  { symbol: "cs", name: "玉米淀粉", exchange: "DCE" },
  { symbol: "jd", name: "鸡蛋", exchange: "DCE" },
  { symbol: "lh", name: "生猪", exchange: "DCE" },
];

function quote(symbol: string, last = "3000") {
  return {
    symbol,
    contract: `${symbol}2701`,
    ts: new Date().toISOString(),
    last,
    pre_settlement: "3000",
    change_pct: 0,
    // 列表 SSE 为 TQ 汇总（md.quotes.batch）；REST 快照保持同源，
    // 避免「LIVE 下 TQ 不得覆盖 CTP 主报价」把批量行情整条拒绝。
    source: "tq",
    quality: "display_only",
    environment: "SIM",
    live: true,
    depth_levels: 1,
    bids: [["2999", "10"]],
    asks: [["3001", "10"]],
  };
}

/** 浏览器内 FakeEventSource：单频道 md.quotes.batch 持续推送全品种行情（≈250 msg/s）。
 *
 *  每 4ms 一帧、帧内只有一个品种价格变化（其余沿用上次快照），既维持 250 msg/s
 *  消息压力，又贴近真实每个品种 2.5 条/秒的价格点速率；同时统计实例数，
 *  用于断言列表页 SSE 连接数恒为 1。 */
async function installQuoteBurst(page: Page): Promise<void> {
  await page.addInitScript((symbols: string[]) => {
    interface BurstWindow extends Window {
      __atsEsInstances?: number;
    }
    const burstWindow = window as BurstWindow;
    burstWindow.__atsEsInstances = 0;

    class BurstEventSource {
      onopen: ((event: Event) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;
      readyState = 1;
      private timer: number | null = null;
      private seq = 0;
      private prices = new Map<string, number>();

      constructor(url: string) {
        burstWindow.__atsEsInstances = (burstWindow.__atsEsInstances ?? 0) + 1;
        const match = /channels=([^&]*)/.exec(url);
        const channels = match ? decodeURIComponent(match[1]).split(",") : [];
        setTimeout(() => this.onopen?.(new Event("open")), 0);
        if (!channels.includes("md.quotes.batch")) return;
        this.timer = window.setInterval(() => {
          this.seq += 1;
          const changed = symbols[this.seq % symbols.length] ?? "rb";
          this.prices.set(changed, 3000 + (this.seq % 400));
          const quotes: Record<string, unknown> = {};
          for (const symbol of symbols) {
            quotes[symbol] = {
              symbol,
              ts: new Date().toISOString(),
              last: String(this.prices.get(symbol) ?? 3000),
              pre_settlement: "3000",
              change_pct: 0,
              avg: "3000",
              volume: "100",
              source: "tq",
              quality: "display_only",
              live: true,
              account_id: null,
            };
          }
          this.onmessage?.(
            new MessageEvent("message", {
              data: JSON.stringify({
                channel: "md.quotes.batch",
                payload: {
                  type: "quotes.batch",
                  source: "tq",
                  count: symbols.length,
                  ts: new Date().toISOString(),
                  quotes,
                },
              }),
            }),
          );
        }, 4);
      }

      close(): void {
        this.readyState = 2;
        if (this.timer !== null) window.clearInterval(this.timer);
      }
    }
    Object.defineProperty(window, "EventSource", {
      configurable: true,
      writable: true,
      value: BurstEventSource,
    });
  }, INSTRUMENTS.map((item) => item.symbol));
}

/** 当日 09:00 起的历史分时（naive 本地时间）：保证 sparkline 无论当前是否在交易时段
 *  都能画出路径——否则收盘/夜盘间隙跑用例时走势区只有 `--`。 */
function todaySeries(closes: number[]): { today_closes: number[]; today_ts: string[]; day_start: string } {
  const now = new Date();
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 9, 0, 0).getTime();
  const pad = (value: number) => String(value).padStart(2, "0");
  const today_ts = closes.map((_, index) => {
    const d = new Date(start + index * 60_000);
    return (
      `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
      `T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
    );
  });
  const dayStart = today_ts[0]?.slice(0, 10) ?? "";
  return { today_closes: closes, today_ts, day_start: dayStart };
}

/** 只 mock 行情接口；slowInstrumentsMs > 0 时模拟慢 instruments 请求。 */
async function installMarketMocks(
  page: Page,
  options: { slowInstrumentsMs?: number } = {},
): Promise<void> {
  const series = todaySeries([3000, 3002, 3001, 3004, 3003, 3005]);
  const instruments = INSTRUMENTS.map((item) => ({
    ...item,
    ...series,
    multiplier: "10",
    tick_size: "1",
    last_close: 3000,
    prev_close: 3000,
    change_pct: 0,
    has_minute: true,
  }));
  const allQuotes = Object.fromEntries(INSTRUMENTS.map((item) => [item.symbol, quote(item.symbol)]));

  await page.route("**/api/market/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path === "/api/market/instruments") {
      if (options.slowInstrumentsMs) {
        await new Promise((resolve) => setTimeout(resolve, options.slowInstrumentsMs));
      }
      return route.fulfill({ json: { instruments } });
    }
    if (path === "/api/market/quotes") {
      return route.fulfill({ json: { quotes: allQuotes } });
    }
    if (path === "/api/market/quote") {
      const symbol = url.searchParams.get("symbol") ?? "rb";
      return route.fulfill({ json: quote(symbol) });
    }
    if (path === "/api/market/bars") {
      return route.fulfill({
        json: {
          symbol: url.searchParams.get("symbol") ?? "rb",
          interval: url.searchParams.get("interval") ?? "day",
          bars: [],
          source: "e2e",
          hint: "E2E mock：无历史 K 线",
        },
      });
    }
    if (path === "/api/market/intervals") {
      return route.fulfill({
        json: {
          intervals: [
            { key: "1m", minutes: 1 },
            { key: "5m", minutes: 5 },
            { key: "day", minutes: 1440 },
          ],
        },
      });
    }
    if (path === "/api/market/ctp/manual-view") {
      return route.fulfill({ json: { status: "ok", accepted: true } });
    }
    return route.continue();
  });
}

test.describe("行情列表响应性（慢加载 / 高频批量行情）", () => {
  test("首次 instruments 慢请求：骨架后卡片可点击，高频 tick 期间进入详情不阻塞", async ({
    page,
  }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page, { slowInstrumentsMs: 1200 });
    await login(page);
    await page.goto("/market");

    // 首次无数据：骨架占位（不是全页 n-spin 遮罩）。
    await expect(page.getByTestId("market-loading")).toBeVisible();
    const rbCard = page.getByTestId("market-card").filter({ hasText: "螺纹钢" });
    await expect(rbCard).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId("market-loading")).toHaveCount(0);

    // 高频批量行情确实在更新列表价格（证明后台持续灌数据）。
    const price = rbCard.locator(".mc-price");
    const before = ((await price.textContent()) ?? "").trim();
    await page.waitForTimeout(400);
    const after = ((await price.textContent()) ?? "").trim();
    expect(after).not.toBe(before);

    // 高频更新期间点击：应立即路由到详情，不等待合并窗口/重渲染结束。
    const started = Date.now();
    await rbCard.click();
    await expect(page).toHaveURL(/\/market\/rb$/, { timeout: 2_000 });
    expect(Date.now() - started).toBeLessThan(2_000);
    await expect(page.locator(".symbol-page")).toBeVisible();
  });

  test("长列表滚动到末尾品种后点击仍可进入详情", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");

    const lastCard = page.getByTestId("market-card").filter({ hasText: "生猪" });
    await expect(lastCard).toBeVisible({ timeout: 10_000 });

    // 高频批量行情更新时滚动到底部再点击。
    await lastCard.scrollIntoViewIfNeeded();
    const started = Date.now();
    await lastCard.click();
    await expect(page).toHaveURL(/\/market\/lh$/, { timeout: 2_000 });
    expect(Date.now() - started).toBeLessThan(2_000);
  });
});

test.describe("行情列表 SSE 连接数", () => {
  test("Network 层只请求单频道 md.quotes.batch（不再订阅 86 个 md.tick）", async ({ page }) => {
    await installMarketMocks(page);
    // 只统计本页面文档内创建的 EventSource：page.on("request") 会把登录后工作台
    // 断线重连的 SSE 一并计入（signal.outcome.owner.*），导致与列表页断言无关的 flake。
    await page.addInitScript(() => {
      interface TrackedWindow extends Window {
        __atsEsUrls?: string[];
      }
      const target = window as TrackedWindow;
      target.__atsEsUrls = [];
      const Original = window.EventSource;
      const Tracked = function (
        this: unknown,
        url: string | URL,
        init?: EventSourceInit,
      ): EventSource {
        target.__atsEsUrls?.push(String(url));
        return new Original(url, init);
      } as unknown as typeof EventSource;
      Object.defineProperty(window, "EventSource", {
        configurable: true,
        writable: true,
        value: Tracked,
      });
    });
    await login(page);
    // 全页导航重建文档：登录页/工作台的 EventSource 记录不会带进列表页。
    await page.goto("/market");
    await expect(page.getByTestId("market-card").first()).toBeVisible({ timeout: 10_000 });

    await expect
      .poll(() =>
        page.evaluate(
          () => (window as Window & { __atsEsUrls?: string[] }).__atsEsUrls?.length ?? 0,
        ),
      )
      .toBeGreaterThan(0);
    const channels = await page.evaluate(() =>
      ((window as Window & { __atsEsUrls?: string[] }).__atsEsUrls ?? []).flatMap(
        (url) => new URL(url, location.origin).searchParams.get("channels")?.split(",") ?? [],
      ),
    );
    expect(new Set(channels)).toEqual(new Set(["md.quotes.batch"]));
  });

  test("86/40 品种列表只建一条 SSE 连接（单频道 md.quotes.batch）", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");
    await expect(page.getByTestId("market-card").first()).toBeVisible({ timeout: 10_000 });

    const instances = await page.evaluate(() => {
      const win = window as Window & { __atsEsInstances?: number };
      return win.__atsEsInstances ?? 0;
    });
    expect(instances).toBe(1);
  });
});

test.describe("行情列表 hover / 详情返回缓存", () => {
  test("高频批量行情下 hover 高亮不被覆盖，点击可进入详情", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");

    const rbCard = page.getByTestId("market-card").filter({ hasText: "螺纹钢" });
    await expect(rbCard).toBeVisible({ timeout: 10_000 });

    // 卡片任何时候都可交互（加载骨架/父级样式不得把 pointer-events 置 none）。
    await expect
      .poll(() => rbCard.evaluate((el) => getComputedStyle(el).pointerEvents))
      .toBe("auto");

    await rbCard.hover();
    // .market-card:hover 的边框强调色（--accent #2f7cf6）必须真实生效。
    await expect
      .poll(() => rbCard.evaluate((el) => getComputedStyle(el).borderColor))
      .toBe("rgb(47, 124, 246)");

    await rbCard.click();
    await expect(page).toHaveURL(/\/market\/rb$/);
    await expect(page.locator(".symbol-page")).toBeVisible();
  });

  test("批量行情更新只 patch 变化卡片：列表 DOM 节点整体复用，无全量重建", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");

    const cards = page.getByTestId("market-card");
    await expect(cards.first()).toBeVisible({ timeout: 10_000 });

    // 给每张卡片打探针：Vue 若重建整棵列表，节点会被替换、探针丢失。
    await page.evaluate(() => {
      document.querySelectorAll<HTMLElement>(".market-card").forEach((el, index) => {
        el.dataset.probe = String(index);
      });
    });
    const probes = () =>
      page.evaluate(() =>
        Array.from(document.querySelectorAll<HTMLElement>(".market-card")).map(
          (el) => el.dataset.probe ?? "",
        ),
      );
    const before = await probes();
    expect(before.length).toBeGreaterThan(10);

    // 跑过多个 1s 走势刷新节拍 + 高频价格合并窗口。
    await page.waitForTimeout(1_500);

    expect(await probes()).toEqual(before);
  });

  test("从详情返回列表：走势区立即复用缓存，不重建 86 张卡片", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");

    const rbCard = page.getByTestId("market-card").filter({ hasText: "螺纹钢" });
    await expect(rbCard.locator(".mc-spark svg")).toBeVisible({ timeout: 10_000 });
    await rbCard.click();
    await expect(page).toHaveURL(/\/market\/rb$/);
    await expect(page.locator(".symbol-page")).toBeVisible();

    await page.goBack();
    await expect(page).toHaveURL(/\/market$/);

    const back = page.getByTestId("market-card").filter({ hasText: "螺纹钢" });
    await expect(back).toBeVisible();
    // 返回后走势区已有 path：复用列表 tickSeries/缓存，而不是等下一个节拍从零重建。
    await expect(back.locator(".mc-spark svg")).toBeVisible();
    await back.hover();
    await expect
      .poll(() => back.evaluate((el) => getComputedStyle(el).borderColor))
      .toBe("rgb(47, 124, 246)");
    await back.click();
    await expect(page).toHaveURL(/\/market\/rb$/);
  });
});

test.describe("行情中心渲染优化（分批刷新 / content-visibility）", () => {
  test("屏外卡片跳过布局，滚动后仍可 hover/点击；分批刷新诊断可读", async ({ page }) => {
    await installQuoteBurst(page);
    await installMarketMocks(page);
    await login(page);
    await page.goto("/market");

    const cards = page.getByTestId("market-card");
    await expect(cards.first()).toBeVisible({ timeout: 10_000 });

    // 86 卡不全量布局：视口外卡片 content-visibility:auto，并声明固有尺寸占位。
    const first = cards.first();
    await expect
      .poll(() => first.evaluate((el) => getComputedStyle(el).contentVisibility))
      .toBe("auto");
    expect(await first.evaluate((el) => getComputedStyle(el).containIntrinsicSize)).not.toBe("");

    // 分批刷新：窗口到期后已执行帧、单帧耗时与待应用品种数都可从诊断读取。
    await expect
      .poll(() =>
        page.evaluate(() => {
          const diag = (window as Window & { __ATS_MARKET_DIAG__?: { listFrames?: number } })
            .__ATS_MARKET_DIAG__;
          return diag?.listFrames ?? 0;
        }),
      )
      .toBeGreaterThan(0);
    const diag = await page.evaluate(() => {
      const state = (window as Window & { __ATS_MARKET_DIAG__?: Record<string, unknown> })
        .__ATS_MARKET_DIAG__;
      return {
        frames: state?.listFrames,
        flushMs: state?.listFlushMs,
        pending: state?.listPending,
      };
    });
    expect(typeof diag.frames).toBe("number");
    expect(typeof diag.flushMs).toBe("number");
    expect(typeof diag.pending).toBe("number");

    // 滚动到屏外品种：卡片进入视口后可 hover/点击，content-visibility 不破坏交互。
    const lastCard = cards.filter({ hasText: "生猪" });
    await lastCard.scrollIntoViewIfNeeded();
    await expect(lastCard).toBeVisible();
    await lastCard.hover();
    await expect
      .poll(() => lastCard.evaluate((el) => getComputedStyle(el).borderColor))
      .toBe("rgb(47, 124, 246)");

    await lastCard.click();
    await expect(page).toHaveURL(/\/market\/lh$/);
  });
});
