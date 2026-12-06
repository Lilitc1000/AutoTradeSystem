/** E2E：K 线拖动/滚轮缩放的交互降载（2026-11-18）。
 *
 *  验证本批行为：
 *  - 拖动/滚轮缩放期间不逐帧重算坐标（`interactionFrames` 增长、`overlayDeferred` 增长）；
 *  - **拖动必须真的平移**：松手 150ms idle 后 `data-visible-from/to` 或
 *    `data-window-start` 至少一项变化（不能只看 diag——实时行情也会触发 diag 计数）；
 *  - 切到 1m（400 根）再拖动：日线 mock 仅 4 根且全部可见，无法验证平移；
 *  - 切周期仍正确装载（`data-interval`），保护线 overlay 不丢。
 *
 *  bars / 保护单全部 page.route mock，不依赖真实行情。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, mockProtectiveRow } from "./e2e_helpers";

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

/** 1m 历史：400 根足够拖动/缩放，窗口不会立刻分页。 */
const MINUTE_BARS: KlineBar[] = Array.from({ length: 400 }, (_, index) => {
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

async function installBarsMock(page: Page): Promise<void> {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    const interval = url.searchParams.get("interval") ?? "day";
    const bars = interval === "1m" ? MINUTE_BARS : DAY_BARS;
    await route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval,
        bars,
        source: "e2e",
      },
    });
  });
}

interface DiagSnapshot {
  interactionFrames: number;
  maxFrameGap: number;
  overlayDeferred: number;
}

function readDiag(page: Page): Promise<DiagSnapshot | null> {
  return page.evaluate(() => {
    const value = (
      window as unknown as {
        __ATS_MARKET_DIAG__?: DiagSnapshot;
      }
    ).__ATS_MARKET_DIAG__;
    if (!value) return null;
    return {
      interactionFrames: value.interactionFrames,
      maxFrameGap: value.maxFrameGap,
      overlayDeferred: value.overlayDeferred,
    };
  });
}

test.describe("详情页 K 线交互降载", () => {
  test("拖动/滚轮缩放期间合并重算，松手后恢复，切周期 overlay 不丢", async ({ page }) => {
    test.setTimeout(90_000);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    const state = defaultMockState([mockAccount(101, "E2E-KLINE-INTERACTION", true)]);
    state.protectiveOrders = [
      mockProtectiveRow({ id: 1, contract: "rb2701", trigger_price: "2900", status: "ARMED" }),
    ];
    await installMock(page, state);
    await installBarsMock(page);
    await page.goto("/market/rb");
    const chart = page.locator(".kline-dom");
    await expect(chart.locator("canvas").first()).toBeVisible({ timeout: 20_000 });
    await expect
      .poll(async () => Number((await chart.getAttribute("data-window-bars")) ?? 0))
      .toBeGreaterThan(0);

    // 切到 1 分（400 根 mock 历史）：日线只有 4 根、全部可见，无法验证平移。
    await page.getByRole("button", { name: "1分", exact: true }).click();
    await expect(chart).toHaveAttribute("data-interval", "1m", { timeout: 10_000 });
    await expect
      .poll(async () => Number((await chart.getAttribute("data-window-bars")) ?? 0))
      .toBeGreaterThan(100);

    const before = await readDiag(page);
    expect(before).not.toBeNull();

    // 拖动前记录视窗锚点：拖动「必须真的平移」，不能只看 diag 计数。
    const readWindowAnchors = async () => ({
      from: await chart.getAttribute("data-visible-from"),
      to: await chart.getAttribute("data-visible-to"),
      windowStart: await chart.getAttribute("data-window-start"),
    });
    const beforeWindow = await readWindowAnchors();

    // 拖拽（真实鼠标：pointerdown → 多次 move → pointerup），落在主图中心（0.35，
    // 避开 0.5 附近可能存在的 pane 分隔线）。
    // 方向：详情页默认停在尾部（视窗贴最新一根），向左拖是看「更晚」的数据 → 没有空间、
    // 不会平移；必须向右拖（内容右移 = 视窗向更早移动）才能断言真实 pan。
    const box = await chart.boundingBox();
    expect(box).not.toBeNull();
    const startX = box!.x + box!.width * 0.3;
    const y = box!.y + box!.height * 0.35;
    await page.mouse.move(startX, y);
    await page.mouse.down();
    for (let step = 1; step <= 12; step += 1) {
      await page.mouse.move(startX + step * 14, y);
      await page.waitForTimeout(16);
    }
    await page.mouse.up();

    // 松手 + idle（150ms）+ rAF 后：视窗锚点必须至少有一项变化（真实平移证据）。
    // 不能只看 diag（interactionFrames/overlayDeferred 会被实时行情触发，不能证明平移）。
    let moved = false;
    try {
      await expect
        .poll(
          async () => {
            const now = await readWindowAnchors();
            return (
              now.from !== beforeWindow.from ||
              now.to !== beforeWindow.to ||
              now.windowStart !== beforeWindow.windowStart
            );
          },
          { timeout: 5_000 },
        )
        .toBe(true);
      moved = true;
    } finally {
      if (!moved) {
        const afterWindow = await readWindowAnchors();
        throw new Error(
          `拖动未改变视窗：before=${JSON.stringify(beforeWindow)} after=${JSON.stringify(afterWindow)}`,
        );
      }
    }

    // 滚轮缩放（独立验证缩放链路）
    await page.mouse.move(box!.x + box!.width * 0.5, y);
    await page.mouse.wheel(0, -240);
    await page.mouse.wheel(0, 240);

    // 交互帧被 rAF 合并记录；overlay 更新在交互期间被推迟
    await expect
      .poll(async () => (await readDiag(page))?.interactionFrames ?? 0, { timeout: 10_000 })
      .toBeGreaterThan(before!.interactionFrames);
    await expect
      .poll(async () => (await readDiag(page))?.overlayDeferred ?? 0, { timeout: 10_000 })
      .toBeGreaterThan(before!.overlayDeferred);

    // 松手 + idle 后补算：可视范围调试锚点更新
    await expect(chart).toHaveAttribute("data-visible-from", /^\d+$/, { timeout: 5_000 });
    await expect(chart).toHaveAttribute("data-visible-to", /^\d+$/, { timeout: 5_000 });

    // 保护线在拖动/缩放后仍存在（overlay 未被交互降载误删）
    await expect
      .poll(async () => (await chart.getAttribute("data-protective-lines")) ?? "0")
      .toBe("1");
    await expect
      .poll(async () => (await chart.getAttribute("data-protective-points")) ?? "")
      .toContain("1:");

    // 切周期：窗口/overlay 恢复，不因交互态残留而丢失
    await page.getByRole("button", { name: "5分", exact: true }).click();
    await expect(chart).toHaveAttribute("data-interval", "5m", { timeout: 10_000 });
    await expect
      .poll(async () => (await chart.getAttribute("data-protective-lines")) ?? "0")
      .toBe("1");

    expect(pageErrors).toEqual([]);
  });
});

test.describe("详情页换月标记（B-5）", () => {
  test("换月事件对齐到当前 bar 显示橙色标记，且不生成点击热区", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    const state = defaultMockState([mockAccount(102, "E2E-ROLL-MARKER", true)]);
    await installMock(page, state);
    await installBarsMock(page);
    await page.route("**/api/market/roll-events**", async (route) => {
      await route.fulfill({
        json: {
          symbol: "rb",
          source: "e2e",
          available: true,
          status: "OK",
          events: [
            {
              ts: "2026-11-15T00:00:00",
              old_contract: "rb2701",
              new_contract: "rb2705",
              old_price: 3001,
              new_price: 3004,
              source: "e2e",
              verified: true,
            },
          ],
        },
      });
    });

    await page.goto("/market/rb");
    const chart = page.locator(".kline-dom");
    await expect(chart.locator("canvas").first()).toBeVisible({ timeout: 20_000 });
    // 换月事件对齐到 2026-11-15 日线后出现 1 个标记；该标记不携带 trade_pk，
    // 因此不会生成 kline-trade-marker-* 点击热区（成交 mock 为空）。
    await expect(chart).toHaveAttribute("data-roll-markers", "1", { timeout: 15_000 });
    await expect(page.locator('[data-testid^="kline-trade-marker-"]')).toHaveCount(0);
  });
});
