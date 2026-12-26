/** S-02 定向 E2E：行情头部高低、五档列对齐、列表实时价、亮色主题、F-72 夜盘分时左侧。
 *
 *  只读行情，不做任何交易写操作；截图落到 backend/data/acceptance/20261110/w12-a-frontend/。
 *  真实 tick 是否可用取决于当前交易时段：快照 `live=false` 时相关断言按 BLOCKED 跳过，
 *  不把「无实时行情」误判为前端失败。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

/** compose 把 E2E_MARKET_SYMBOL 映射为 `${E2E_MARKET_SYMBOL:-}`，未设置时是空串而非 undefined；
 *  必须用 `||` 回退，否则 `/market/` 不匹配详情路由，整组详情用例会停回列表页。 */
const SYMBOL = process.env.E2E_MARKET_SYMBOL || "ag";
const SHOT_DIR = resolveShotDir(process.env.E2E_SHOT_DIR, "market-quotes");

/** 1 档深度（SimNow 常态）：mock 单个 quote，避免真实 tick 把档位补回五档。
 *  必须带 source/quality/environment/depth_levels；ts 用当前时间，
 *  否则展示层按快照时效降级为「已过期」。 */
const ONE_LEVEL_QUOTE = {
  symbol: SYMBOL,
  contract: `${SYMBOL}2702`,
  ts: new Date().toISOString(),
  last: "12666",
  pre_settlement: "12610",
  change_pct: 0.44,
  open: "12700",
  high: "12710",
  low: "12600",
  volume: "278235",
  open_interest: "249137",
  bids: [["12665", "8"]],
  asks: [["12667", "23"]],
  depth_levels: 1,
  source: "ctp",
  quality: "executable",
  environment: "LIVE",
  change_base_source: "ctp",
  quote_unavailable_reason: null,
  live: true,
};

/** 5 档完整快照：行情头部与五档布局断言不依赖运行态后端是否已部署新行情字段。 */
const FIVE_LEVEL_QUOTE = {
  ...ONE_LEVEL_QUOTE,
  last: "12660",
  change_pct: 0.4,
  depth_levels: 5,
  bids: [
    ["12659", "8"],
    ["12658", "10"],
    ["12657", "21"],
    ["12656", "10"],
    ["12655", "17"],
  ],
  asks: [
    ["12661", "23"],
    ["12662", "13"],
    ["12663", "8"],
    ["12664", "16"],
    ["12665", "19"],
  ],
};

/** 禁用 SSE：1 档深度用例只验证盘口颜色，真实 tick 会覆盖 mock 快照。 */
async function disableSse(page: Page): Promise<void> {
  await page.addInitScript(() => {
    class SilentEventSource {
      onopen: (() => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onerror: (() => void) | null = null;
      readyState = 1;
      close(): void {}
    }
    Object.defineProperty(window, "EventSource", {
      configurable: true,
      writable: true,
      value: SilentEventSource,
    });
  });
}

function rgbOf(cssVar: string): string {
  const hex = cssVar.trim().replace("#", "");
  const full =
    hex.length === 3
      ? hex
          .split("")
          .map((c) => c + c)
          .join("")
      : hex;
  const r = parseInt(full.slice(0, 2), 16);
  const g = parseInt(full.slice(2, 4), 16);
  const b = parseInt(full.slice(4, 6), 16);
  return `rgb(${r}, ${g}, ${b})`;
}

async function shot(page: Page, name: string): Promise<void> {
  // 主题切换有 0.18s 过渡、分时图渲染有 500ms 节流：截图前等一拍，避免拍到过渡中间态/空画布
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

async function liveQuote(page: Page): Promise<Record<string, unknown> | null> {
  const resp = await page.request.get(`/api/market/quote?symbol=${SYMBOL}`);
  if (!resp.ok()) return null;
  return (await resp.json()) as Record<string, unknown>;
}

test.describe("S-02 一档深度盘口方向色 @real-feed", () => {
  test("仅 1 档深度时买盘仍为买盘色（不按 nth-child/档位数量切色）", async ({ page }) => {
    await disableSse(page);
    await page.route("**/api/market/quote?symbol=*", (route) => route.fulfill({ json: ONE_LEVEL_QUOTE }));
    await login(page);
    await page.goto(`/market/${SYMBOL}`);
    await expect(page.locator(".orderbook")).toBeVisible({ timeout: 15_000 });
    // 按实际 depth_levels 渲染固定 5 档网格，不足档位用 -- 占位（不补 TQ 档位）
    await expect(page.locator(".ob-row")).toHaveCount(10);
    await expect(page.locator(".ob-row.ask-row")).toHaveCount(5);
    await expect(page.locator(".ob-row.bid-row")).toHaveCount(5);
    await expect(page.locator(".ob-row.ob-placeholder")).toHaveCount(8);
    await expect(page.getByTestId("orderbook-note")).toContainText("仅 1 档");

    const colors = await page.evaluate(() => {
      const root = getComputedStyle(document.documentElement);
      const colorOf = (selector: string): string => {
        const el = document.querySelector(selector);
        return el ? getComputedStyle(el).color : "";
      };
      const bgOf = (selector: string): string => {
        const el = document.querySelector(selector);
        return el ? getComputedStyle(el).backgroundColor : "";
      };
      return {
        up: root.getPropertyValue("--up"),
        down: root.getPropertyValue("--down"),
        ask: colorOf(".ask-row .ob-price"),
        bid: colorOf(".bid-row .ob-price"),
        askBar: bgOf(".ask-row .ob-bar"),
        bidBar: bgOf(".bid-row .ob-bar"),
      };
    });
    const up = rgbOf(colors.up);
    const down = rgbOf(colors.down);
    expect(colors.ask).toBe(down);
    expect(colors.bid).toBe(up);
    expect(colors.askBar).toContain(down.slice(4, -1));
    expect(colors.bidBar).toContain(up.slice(4, -1));

    await shot(page, "s02-orderbook-1level-dark");
  });
});

test.describe("S-02 行情详情 @real-feed", () => {
  test("最高/最低有值、五档中间价与档位行同列、价格与涨幅留空格", async ({ page }) => {
    // 运行态后端若未部署 source/quality，真实快照会被前端按「静态历史」显示 --。
    // 本用例只验证头部/五档布局，用真实契约形状的 mock 快照隔离后端版本差异。
    await disableSse(page);
    await page.route("**/api/market/quote?symbol=*", (route) => route.fulfill({ json: FIVE_LEVEL_QUOTE }));
    await login(page);
    await page.goto(`/market/${SYMBOL}`);
    await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText("五档盘口")).toBeVisible();

    // 最高/最低只取快照同源字段（mock 提供 high/low）
    const stats = page.locator(".qh-stats");
    await expect(stats).not.toContainText("最高 --", { timeout: 15_000 });
    await expect(stats).not.toContainText("最低 --", { timeout: 15_000 });
    // 实时价每 tick 变化，不能与请求瞬间的值比相等：断言「价格 + 非空涨幅」格式
    // （同时覆盖「价格与涨幅之间留空格」与同源昨结算补算）
    await expect(page.locator(".qh-price")).toHaveText(/^\d[\d,]*\.\d{2}\s+[+-]\d+\.\d{2}%$/);

    // 五档：中间价行与档位行共用列宽（F-70）
    const priceBox = await page.locator(".ob-row .ob-price").first().boundingBox();
    const midPriceBox = await page.locator(".ob-last .ob-last-price").boundingBox();
    const qtyBox = await page.locator(".ob-row .ob-qty").first().boundingBox();
    const pctBox = await page.locator(".ob-last .ob-pct").boundingBox();
    expect(priceBox).not.toBeNull();
    expect(midPriceBox).not.toBeNull();
    expect(qtyBox).not.toBeNull();
    expect(pctBox).not.toBeNull();
    // 价格列同起点
    expect(Math.abs(midPriceBox!.x - priceBox!.x)).toBeLessThanOrEqual(1);
    // 量/涨幅列同右边界
    expect(Math.abs(pctBox!.x + pctBox!.width - (qtyBox!.x + qtyBox!.width))).toBeLessThanOrEqual(1);
    // 价格与涨幅之间留空格（不粘连）
    expect(pctBox!.x - (midPriceBox!.x + midPriceBox!.width)).toBeGreaterThanOrEqual(4);

    const pct = await page.locator(".ob-last .ob-pct").innerText();
    expect(pct).not.toBe("--");
    expect(pct.trim()).toMatch(/%$/);

    await shot(page, "s02-detail-dark");
  });

  test("列表盘中价格使用实时快照而非日线收盘（F-18）", async ({ page }) => {
    await login(page);
    const instrumentResp = await page.request.get("/api/market/instruments");
    const instruments = instrumentResp.ok()
      ? (
          (await instrumentResp.json()) as {
            instruments: { symbol: string; last_close: number | null }[];
          }
        ).instruments
      : [];
    const dailyClose = instruments.find((item) => item.symbol === SYMBOL)?.last_close ?? null;

    await page.goto("/market");
    const search = page.getByPlaceholder("搜索品种代码或名称，如 rb / 螺纹钢");
    await search.fill(SYMBOL);
    await expect(page.locator(".market-card").first()).toBeVisible({ timeout: 15_000 });
    const card = page.locator(".market-card").first();
    await expect(card.locator(".mc-symbol")).toHaveText(SYMBOL);

    // 先探测是否真有盘中实时快照：非交易时段/隔离栈无实时源时，后端可能返回不可用项，
    // 或 source=parquet-day、quality=stale、live=false 的日线回落。这些都不是 F-18 的
    // “盘中实时价”，必须明确 skip：不能把日线回落与日线收盘互比后假装通过，也不能让
    // 页面匹配轮询在无 last 时超时误报失败。
    type QuoteProbe = { last?: string; source?: string; quality?: string; live?: boolean };
    let liveLast: number | null = null;
    let hasSource = false;
    let isLiveSnapshot = false;
    let probe: QuoteProbe | null = null;
    const probeDeadline = Date.now() + 15_000;
    while (Date.now() < probeDeadline) {
      const resp = await page.request.get(`/api/market/quotes?symbols=${SYMBOL}`);
      if (resp.ok()) {
        const body = (await resp.json()) as { quotes: Record<string, QuoteProbe> };
        probe = body.quotes?.[SYMBOL] ?? null;
        const parsedLast = Number(probe?.last);
        if (probe?.last && Number.isFinite(parsedLast) && parsedLast > 0) {
          liveLast = parsedLast;
          hasSource = Boolean(probe.source) && Boolean(probe.quality);
          isLiveSnapshot = probe.live === true && probe.source !== "parquet-day";
          break;
        }
      }
      await page.waitForTimeout(500);
    }

    test.skip(liveLast === null, "无实时快照（非交易时段或实时行情不可用）");
    if (!hasSource) {
      // 旧后端没有 source/quality：页面必须显示 --，不得用 last/日线收盘冒充实时。
      await expect(card.locator(".mc-price")).toContainText("--");
      test.skip(true, "运行态后端未提供 source/quality（F80-B 未部署）：页面按静态历史显示 --");
    }
    test.skip(
      !isLiveSnapshot,
      `批量快照非实时（source=${probe?.source ?? "none"}, quality=${probe?.quality ?? "none"}, live=${String(probe?.live ?? false)}）：非交易时段/实时行情未就绪，跳过 F-18 盘中价对比`,
    );

    // 列表轮询 5s：每次 poll 重新取当前快照，只要求同量级（盘中价格每 tick 会变，
    // 不能与某一瞬间的快照比相等）。
    await expect
      .poll(
        async () => {
          const resp = await page.request.get(`/api/market/quotes?symbols=${SYMBOL}`);
          if (!resp.ok()) return false;
          const body = (await resp.json()) as { quotes: Record<string, QuoteProbe> };
          const quote = body.quotes?.[SYMBOL];
          const last = Number(quote?.last);
          if (quote?.live !== true || !Number.isFinite(last) || last <= 0) return false;
          const text = await card.locator(".mc-price").innerText();
          const shown = Number(text.replace(/,/g, "").split(/\s/)[0]);
          if (!Number.isFinite(shown)) return false;
          liveLast = last;
          return Math.abs(shown - liveLast) <= Math.max(liveLast * 0.005, 1);
        },
        { timeout: 15_000, intervals: [500, 1000, 2000] },
      )
      .toBe(true);
    // 日线收盘与盘中实时价明显不同时，卡片必须展示实时价（F-18 回归点）
    if (dailyClose !== null && Math.abs(liveLast! - dailyClose) > Math.abs(liveLast!) * 0.005) {
      const text = await card.locator(".mc-price").innerText();
      const shown = Number(text.replace(/,/g, "").split(/\s/)[0]);
      expect(Math.abs(shown - dailyClose)).toBeGreaterThan(Math.abs(liveLast! - dailyClose) / 2);
    }

    await shot(page, "s02-market-list");
  });
});

test.describe("S-02 F-72 夜盘分时左侧 @real-feed", () => {
  test("历史 1m bars 填充订阅前时段，tick 接续且不混往日", async ({ page }) => {
    await login(page);
    await page.goto(`/market/${SYMBOL}`);
    await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
    await page.getByRole("button", { name: "分时" }).click();

    const chart = page.getByTestId("timeshare-chart");
    await expect(chart).toBeVisible();
    // 至少要有历史 bars（左侧填充），不能只有订阅后的 tick
    await expect.poll(async () => Number(await chart.getAttribute("data-bars-points")), { timeout: 20_000 }).toBeGreaterThan(0);
    const barsPoints = Number(await chart.getAttribute("data-bars-points"));
    // ag 夜盘 21:00 起每根 1m；夜盘 3 小时后应远多于几十根（证明左侧 21:00-订阅前被填充）
    expect(barsPoints).toBeGreaterThan(60);

    const firstTs = await chart.getAttribute("data-first-ts");
    const lastTs = await chart.getAttribute("data-last-ts");
    expect(firstTs).toBeTruthy();
    expect(lastTs).toBeTruthy();
    // 首点必须显著早于末点（不是订阅后的一小段）
    expect(new Date(lastTs!).getTime() - new Date(firstTs!).getTime()).toBeGreaterThan(30 * 60_000);
    // 夜盘品种：首点是 21:00 开盘（本地 TZ=Asia/Shanghai）
    expect(new Date(firstTs!).getHours()).toBe(21);

    const quote = await liveQuote(page);
    if (quote?.live === true) {
      // 实时 tick 存在时：points 必须由 bars + tick 共同构成
      await expect.poll(async () => Number(await chart.getAttribute("data-tick-points")), { timeout: 20_000 }).toBeGreaterThan(0);
      const points = Number(await chart.getAttribute("data-points"));
      const ticks = Number(await chart.getAttribute("data-tick-points"));
      expect(points).toBeGreaterThanOrEqual(barsPoints + ticks);
    }

    await page.waitForTimeout(800); // ECharts 渲染节流 500ms
    await shot(page, "s02-timeshare-night-dark");
  });
});

test.describe("S-02 亮色主题图表 @real-feed", () => {
  test("K 线/分时坐标轴、网格、提示框随 data-theme 重绘", async ({ page }) => {
    await login(page);
    await page.goto(`/market/${SYMBOL}`);
    await expect(page.locator(".chart-card")).toBeVisible({ timeout: 15_000 });
    // K 线（默认模式）
    await expect(page.locator(".kline-dom canvas").first()).toBeVisible();
    await page.locator(".topbar").getByText("暗色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await shot(page, "s02-detail-light-kline");

    await page.getByRole("button", { name: "分时" }).click();
    await expect(page.getByTestId("timeshare-chart")).toBeVisible();
    await shot(page, "s02-detail-light-timeshare");

    // 切回暗色，保证后续用例/截图状态一致
    await page.locator(".topbar").getByText("亮色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  });
});
