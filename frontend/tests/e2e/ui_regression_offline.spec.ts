/** F 类 IU 离线补证中的浏览器可测项（2026-11-22）。
 *
 *  真实 Chromium + 真实后端登录；行情/交易数据用现有 E2E mock fixture（隔离栈无行情源）。
 *  - F-70：五档盘口档位行与中间价行共用三列（价格列/数量列 x 对齐）
 *  - F-97：总览资金来源/持仓浮盈来源标识（BROKER → 「柜台」，缺失 → 「未知」，不自算）
 *  其余 F-08/F-11/F-31/F-32/F-44/F-63/F-77/F-102/F-107/F-109/F-113 复用
 *  已有后端 pytest / Vitest / 真实 E2E（见 acceptance/20261122/f-iu/README.md）。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = resolveShotDir(process.env.E2E_SHOT_DIR ? `${process.env.E2E_SHOT_DIR}/f-iu` : undefined, "f-iu");

const QUOTE_5 = {
  symbol: "rb",
  contract: "rb2701",
  ts: new Date().toISOString(),
  last: "3000",
  pre_settlement: "2990",
  change_pct: 0.33,
  open: "2995",
  high: "3005",
  low: "2988",
  volume: "10000",
  open_interest: "20000",
  source: "ctp",
  quality: "executable",
  environment: "LIVE",
  depth_levels: 5,
  live: true,
  bids: [
    ["2999", "10"],
    ["2998", "12"],
    ["2997", "8"],
    ["2996", "15"],
    ["2995", "9"],
  ],
  asks: [
    ["3000", "11"],
    ["3001", "13"],
    ["3002", "7"],
    ["3003", "16"],
    ["3004", "10"],
  ],
};

async function installQuote5(page: Page): Promise<void> {
  await page.route("**/api/market/quote**", (route) => route.fulfill({ json: QUOTE_5 }));
}

/** F-97：在 installMock 之后注册，覆盖为带 field_sources 的柜台快照；
 *  持仓浮盈缺失（float_pnl=null）用于验证「未知」而非前端自算 0。 */
async function installF97Routes(page: Page, accountId: number): Promise<void> {
  await page.route("**/api/trading/account-summary**", (route) =>
    route.fulfill({
      json: {
        equity: "111111.00",
        realized: "0",
        unrealized: "0",
        margin_used: "0",
        available: "111111.00",
        risk_ratio: "0",
        position_count: 1,
        initial_capital: "1000000",
        pnl_date: null,
        estimated: false,
        source: "BROKER",
        broker_checked_at: new Date().toISOString(),
        account_id: accountId,
        aggregate: false,
        pnl_scope: "account",
        daily_pnl_available: true,
        pnl_instances: 1,
        pnl_account_id: accountId,
        field_sources: { equity: "broker", margin_used: "broker", unrealized: "broker" },
        estimated_fields: [],
      },
    }),
  );
  await page.route("**/api/trading/positions**", (route) =>
    route.fulfill({
      json: {
        positions: [
          {
            id: 0,
            instance_id: "broker",
            contract: "rb2701",
            symbol: "rb",
            direction: "LONG",
            quantity: "1",
            today_quantity: "1",
            yesterday_quantity: "0",
            avg_price: "3000",
            updated_at: new Date().toISOString(),
            account_id: accountId,
            source: "BROKER",
            float_pnl: null,
            float_pnl_source: null,
          },
        ],
        local_positions: [],
        broker_positions: [],
        source: "BROKER",
        broker_available: true,
        broker_ok: true,
        broker_checked_at: new Date().toISOString(),
        account_id: accountId,
        aggregate: false,
      },
    }),
  );
}

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(200);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png`, fullPage: true });
}

test.describe("F 类浏览器可测项（真实后端登录）", () => {
  test("F-70 五档盘口：档位行/中间价行价格列与数量列对齐", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await login(page);
    await installMock(page, defaultMockState([mockAccount(101, "E2E-F70", true)]));
    await installQuote5(page);
    await page.goto("/market/rb");
    await expect(page.locator(".ob-row")).toHaveCount(10);
    await expect(page.locator(".ob-last")).toBeVisible();

    const xs = await page.evaluate(() => {
      const boxes = (sel: string) =>
        Array.from(document.querySelectorAll(sel)).map((el) => {
          const r = el.getBoundingClientRect();
          return { left: r.left, right: r.right };
        });
      const last = document.querySelector(".ob-last-price")!.getBoundingClientRect();
      const pct = document.querySelector(".ob-last .ob-pct")!.getBoundingClientRect();
      return {
        price: boxes(".ob-row .ob-price"),
        qty: boxes(".ob-row .ob-qty"),
        lastPrice: { left: last.left, right: last.right },
        pct: { left: pct.left, right: pct.right },
      };
    });
    const spread = (values: number[]) => Math.max(...values) - Math.min(...values);
    // 价格列：10 档行 left 一致，且中间价 left 与档位行同一列
    expect(spread(xs.price.map((b) => b.left))).toBeLessThan(1);
    expect(Math.abs(xs.lastPrice.left - xs.price[0].left)).toBeLessThan(1);
    // 数量列右对齐：10 档行 right 一致
    expect(spread(xs.qty.map((b) => b.right))).toBeLessThan(1);
    // 涨幅列与数量列同为右对齐列
    expect(Math.abs(xs.pct.right - xs.qty[0].right)).toBeLessThan(1);
    await shot(page, "F70-orderbook-aligned");
  });

  test("F-97 总览：资金来源/持仓浮盈标「柜台」，不自算不加 0", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await login(page);
    await installMock(page, defaultMockState([mockAccount(101, "E2E-F97", true)]));
    await installF97Routes(page, 101);
    await page.goto("/dashboard");
    await expect(page.getByTestId("summary-source")).toContainText("柜台", { timeout: 15_000 });
    await expect(page.getByTestId("summary-equity-source")).toContainText("柜台");
    await expect(page.getByTestId("summary-margin-source")).toContainText("柜台");
    await expect(page.getByTestId("summary-unrealized-source")).toContainText("柜台");
    await expect(page.getByTestId("position-source").first()).toContainText("柜台");
    // 后端权威浮盈缺失时显示 -- 而不是 0（单元格内含来源子标签）
    const pnl = await page.getByTestId("position-pnl").first().innerText();
    expect(pnl.trim()).toMatch(/^--/);
    expect(pnl).not.toContain("0.00");
    await expect(page.getByTestId("position-pnl-source").first()).toContainText("未知");
    await shot(page, "F97-dashboard-sources");
  });
});
