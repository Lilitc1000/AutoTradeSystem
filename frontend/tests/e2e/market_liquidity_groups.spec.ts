/** B7 / R-21：回测品种树按交易所适当性三组展示、散户评级、默认勾选与旧响应兼容。
 *
 *  覆盖：
 *  - 新响应：50 万门槛 / 10 万门槛 / 散户可做 / 数据不足；散户组高/中默认勾选，
 *    门槛组与 LOW 不默认；DOM 不出现 NO_GATE / GATE_* 等内部枚举；
 *  - stale：提示「流动性快照已过期」且默认空，仍可手动选择；
 *  - 旧响应（只有 liquidity_tier）：按旧六档展示，默认高 + 中，不崩。
 *
 *  fixture mock，不依赖真实回测/流动性快照；登录走真实会话。
 */

import { expect, test, type Locator, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount } from "./e2e_helpers";

const A = mockAccount(201, "E2E-B7-A", true);

interface MockInstrument {
  symbol: string;
  name: string;
  exchange: string;
  multiplier: string;
  tick_size: string;
  last_close: number;
  prev_close: number;
  change_pct: number;
  has_minute: boolean;
  [key: string]: unknown;
}

function baseInstrument(symbol: string, name: string): MockInstrument {
  return {
    symbol,
    name,
    exchange: "SHFE",
    multiplier: "10",
    tick_size: "1",
    last_close: 100,
    prev_close: 99,
    change_pct: 0.1,
    has_minute: true,
  };
}

const NEW_INSTRUMENTS: MockInstrument[] = [
  { ...baseInstrument("IF", "沪深300"), liquidity_group: "GATE_500K", default_selected: false, retail_reason: "NOT_ELIGIBLE" },
  { ...baseInstrument("i", "铁矿石"), liquidity_group: "GATE_100K", default_selected: false, retail_reason: "NOT_ELIGIBLE" },
  { ...baseInstrument("rb", "螺纹钢"), liquidity_group: "RETAIL", retail_grade: "HIGH", retail_grade_label: "高", retail_rank: 1, retail_reason: "TOP20", default_selected: true, retail_score: 12345678900 },
  { ...baseInstrument("cu", "沪铜"), liquidity_group: "RETAIL", retail_grade: "MEDIUM", retail_grade_label: "中", retail_rank: 21, retail_reason: "RANK_21_40", default_selected: true },
  { ...baseInstrument("jd", "鸡蛋"), liquidity_group: "RETAIL", retail_grade: "LOW", retail_grade_label: "低", retail_rank: 41, retail_reason: "RANK_BEYOND_40", default_selected: false },
  { ...baseInstrument("xx", "无映射"), liquidity_group: "UNKNOWN", retail_reason: "NO_MAPPING", default_selected: false },
];

const NEW_META = {
  as_of: "2026-11-14",
  stale: false,
  stale_reason: null,
  default_symbols: ["rb", "cu"],
};

const LEGACY_INSTRUMENTS: MockInstrument[] = [
  { ...baseInstrument("rb", "螺纹钢"), liquidity_tier: "HIGH" },
  { ...baseInstrument("cu", "沪铜"), liquidity_tier: "MEDIUM" },
  { ...baseInstrument("jd", "鸡蛋"), liquidity_tier: "LOW" },
];

async function installBacktestRoutes(page: Page): Promise<void> {
  await page.route(/\/api\/backtest\//, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/backtest/runs") return route.fulfill({ json: { runs: [] } });
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });
  await page.route(/\/api\/strategies(\/|$)/, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/strategies") return route.fulfill({ json: { strategies: [] } });
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });
}

async function openCreateModal(page: Page): Promise<Locator> {
  await page.goto("/backtest");
  await page.getByTestId("backtest-create").click();
  const modal = page.getByTestId("backtest-create-modal");
  await expect(modal).toBeVisible();
  return modal;
}

async function openTree(page: Page, modal: Locator) {
  const selector = modal.getByTestId("backtest-instrument-select");
  await expect(selector).toBeVisible();
  await selector.locator(".n-base-selection").click({ position: { x: 6, y: 6 } });
  const treeMenu = page.locator(".n-tree-select-menu");
  await expect(treeMenu).toBeVisible();
  return { selector, treeMenu };
}

test.describe("B7 流动性分组", () => {
  test("新响应：三组 + 散户评级 + 只默认散户高/中", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await installMock(page, defaultMockState([A]));
    await installBacktestRoutes(page);
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({ json: { instruments: NEW_INSTRUMENTS, liquidity_meta: NEW_META } }),
    );

    const modal = await openCreateModal(page);
    await expect(modal.getByTestId("backtest-instrument-select")).toContainText("rb");
    const { treeMenu } = await openTree(page, modal);

    await expect(treeMenu).toContainText("50 万门槛（1）");
    await expect(treeMenu).toContainText("10 万门槛（1）");
    await expect(treeMenu).toContainText("散户可做（3）");
    await expect(treeMenu).toContainText("数据不足（1）");
    // 内部枚举与 NO_GATE 不得作为展示文本出现
    await expect(treeMenu).not.toContainText("NO_GATE");
    await expect(treeMenu).not.toContainText("GATE_500K");
    await expect(treeMenu).not.toContainText("RETAIL");

    const node = (text: string) => treeMenu.locator(".n-tree-node").filter({ hasText: text });
    // 散户组叶子带高/中/低徽标
    await expect(node("rb · 螺纹钢")).toContainText("高");
    await expect(node("cu · 沪铜")).toContainText("中");
    await expect(node("jd · 鸡蛋")).toContainText("低");

    // 默认只选散户高 + 中；门槛组/低评级/数据不足不默认
    await expect(node("rb · 螺纹钢").locator(".n-checkbox--checked")).toHaveCount(1);
    await expect(node("cu · 沪铜").locator(".n-checkbox--checked")).toHaveCount(1);
    await expect(node("jd · 鸡蛋").locator(".n-checkbox--checked")).toHaveCount(0);
    await expect(node("IF · 沪深300").locator(".n-checkbox--checked")).toHaveCount(0);
    await expect(node("xx · 无映射").locator(".n-checkbox--checked")).toHaveCount(0);

    // 门槛组 tooltip：不参与默认排名（title 属性）
    await expect(node("IF · 沪深300").locator('[title="不参与默认排名"]')).toHaveCount(1);
  });

  test("stale：提示过期且默认空，可手动选择", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await installMock(page, defaultMockState([A]));
    await installBacktestRoutes(page);
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({
        json: {
          instruments: NEW_INSTRUMENTS.map((item) => ({
            ...item,
            liquidity_group: "UNKNOWN",
            retail_grade: null,
            default_selected: false,
          })),
          liquidity_meta: {
            as_of: "2026-11-10",
            stale: true,
            stale_reason: "STALE",
            default_symbols: [],
          },
        },
      }),
    );

    const modal = await openCreateModal(page);
    await expect(modal.getByTestId("backtest-liquidity-notice")).toContainText(
      "流动性快照已过期",
    );
    const { treeMenu } = await openTree(page, modal);
    await expect(treeMenu).toContainText("数据不足（6）");
    await expect(treeMenu.locator(".n-checkbox--checked")).toHaveCount(0);

    // 手动仍可勾选任一品种
    await treeMenu.locator(".n-tree-node").filter({ hasText: "rb · 螺纹钢" }).click();
    await expect(
      treeMenu.locator(".n-tree-node").filter({ hasText: "rb · 螺纹钢" }).locator(".n-checkbox--checked"),
    ).toHaveCount(1);
  });

  test("旧响应：按旧六档展示且默认高/中，不崩", async ({ page }) => {
    test.setTimeout(60_000);
    await login(page);
    await installMock(page, defaultMockState([A]));
    await installBacktestRoutes(page);
    await page.route("**/api/market/instruments**", (route) =>
      route.fulfill({ json: { instruments: LEGACY_INSTRUMENTS } }),
    );

    const modal = await openCreateModal(page);
    const { treeMenu } = await openTree(page, modal);
    await expect(treeMenu).toContainText("高流动性（1）");
    await expect(treeMenu).toContainText("中流动性（1）");
    await expect(treeMenu).toContainText("低流动性（1）");
    await expect(treeMenu).not.toContainText("散户可做");
    await expect(
      treeMenu.locator(".n-tree-node").filter({ hasText: "rb · 螺纹钢" }).locator(".n-checkbox--checked"),
    ).toHaveCount(1);
    await expect(
      treeMenu.locator(".n-tree-node").filter({ hasText: "jd · 鸡蛋" }).locator(".n-checkbox--checked"),
    ).toHaveCount(0);
  });
});
