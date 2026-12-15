/** CTP-E：K 线 bar 来源/回退/不完整徽标（全 mock，不依赖 CTP/TQ 实时链路）。
 *
 *  验收点（`docs/features/system-trading.md`「CTP bar / 策略选源 / 保护单回退」）：
 *  - LIVE canonical 为 TQ → 徽标「TQ 回退」，不得显示 CTP 实时；
 *  - REST 历史行无 source → 「历史」，不冒充实时来源；
 *  - partial 提示按周期扩展（不再只写「日线数据不完整」）。
 */
import { expect, test } from "@playwright/test";
import { login } from "./e2e_helpers";
import { disableSse, installMarketShell, installSingleAccount } from "./market_fixtures";

const SYMBOL = "rb";
const ACCOUNT_ID = 9911;

function bar(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    ts: "2026-11-21T09:30:00",
    open: 3500,
    high: 3518,
    low: 3490,
    close: 3510,
    volume: 40,
    open_interest: 1000,
    final: true,
    ...overrides,
  };
}

test.describe("CTP-E bar 来源徽标", () => {
  test.beforeEach(async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await disableSse(page);
    await login(page);
    await installSingleAccount(page, { id: ACCOUNT_ID, name: "E2E-BAR-SRC", userId: "e2e-barsrc" });
    await installMarketShell(page, { accountId: ACCOUNT_ID, symbol: SYMBOL });
  });

  test("LIVE canonical 为 TQ：显示 TQ 回退，不显示 CTP", async ({ page }) => {
    await page.route("**/api/market/bars**", (route) =>
      route.fulfill({
        json: { symbol: SYMBOL, interval: "day", bars: [bar({ source: "tq" })], source: "parquet" },
      }),
    );
    await page.goto(`/market/${SYMBOL}`);

    const tag = page.getByTestId("bar-source-tag");
    await expect(tag).toHaveText("TQ 回退");
    await expect(tag).not.toHaveText("CTP");
  });

  test("REST 历史行无 source：显示历史", async ({ page }) => {
    await page.route("**/api/market/bars**", (route) =>
      route.fulfill({
        json: { symbol: SYMBOL, interval: "day", bars: [bar()], source: "parquet" },
      }),
    );
    await page.goto(`/market/${SYMBOL}`);
    await expect(page.getByTestId("bar-source-tag")).toHaveText("历史 K 线");
  });

  test("partial 提示按周期扩展（5m），合并进来源徽标 note，不再出现第二个 partial tag", async ({ page }) => {
    await page.route("**/api/market/bars**", (route) =>
      route.fulfill({
        json: {
          symbol: SYMBOL,
          interval: "5m",
          bars: [bar({ partial: true, final: false })],
          source: "parquet",
        },
      }),
    );
    await page.goto(`/market/${SYMBOL}`);
    await page.getByRole("button", { name: "5分", exact: true }).click();
    await expect(page.getByTestId("bar-source-note")).toContainText("5 分钟数据不完整");
    await expect(page.getByTestId("bar-partial-hint")).toHaveCount(0);
    await expect(page.getByTestId("bar-source-tag")).toHaveCount(1);
  });

  test.describe("窄屏工具栏", () => {
    for (const width of [900, 760]) {
      test(`${width}px：工具栏换行，来源徽标/保护单按钮不挤压、页面无横滚`, async ({ page }) => {
        await page.setViewportSize({ width, height: 800 });
        await page.route("**/api/market/bars**", (route) =>
          route.fulfill({
            json: {
              symbol: SYMBOL,
              interval: "day",
              bars: [bar({ source: "tq", partial: true, final: false })],
              source: "parquet",
            },
          }),
        );
        await page.goto(`/market/${SYMBOL}`);

        const toolbar = page.locator(".chart-toolbar");
        const actions = page.locator(".toolbar-actions");
        await expect(toolbar).toBeVisible();
        await expect(page.getByTestId("bar-source-tag")).toBeVisible();
        await expect(page.getByTestId("protective-entry")).toBeVisible();

        // ≤900：动作区整体换到下一行，而不是把来源徽标/保护单按钮挤出视口。
        const modeBox = await page.locator(".mode-switch").boundingBox();
        const actionsBox = await actions.boundingBox();
        expect(modeBox).not.toBeNull();
        expect(actionsBox).not.toBeNull();
        expect(actionsBox!.y).toBeGreaterThanOrEqual(modeBox!.y + modeBox!.height - 1);

        for (const selector of ["[data-testid=bar-source-badge]", "[data-testid=protective-entry]"]) {
          const box = await page.locator(selector).boundingBox();
          expect(box).not.toBeNull();
          expect(box!.x).toBeGreaterThanOrEqual(0);
          expect(box!.x + box!.width).toBeLessThanOrEqual(width + 1);
        }
        // 来源 note 窄屏收起，完整说明保留在徽标 title。
        if (width <= 900) {
          await expect(page.getByTestId("bar-source-note")).toBeHidden();
          await expect(page.getByTestId("bar-source-tag")).toHaveAttribute("title", /5 分钟|日线/);
        }
        const overflow = await page.evaluate(() => {
          const root = document.documentElement;
          return root.scrollWidth - root.clientWidth;
        });
        expect(overflow).toBeLessThanOrEqual(1);
      });
    }
  });
});
