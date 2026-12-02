/** U-09：保护单触发价/数量按字段精度展示（真实后端）。
 *
 *  后端仍按 Decimal scale 序列化（如 "1.00000000"/"1.0000"），前端负责按
 *  tick_size / 整数手数格式化；这里只断言页面展示，不要求 API 原始字符串。
 */
import { expect, test } from "@playwright/test";
import { openTradingDeskTab } from "./e2e_helpers";
import { loginWithSeededAccount, shot } from "./ui_acceptance_helpers";

test.describe("U-09 数值精度（真实后端）", () => {
  test("保护单触发价/数量按字段精度展示，不透出 Decimal 尾部零", async ({ page }) => {
    const accountId = await loginWithSeededAccount(page);
    const resp = await page.request.get(`/api/protective-orders?account_id=${accountId}`);
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as {
      protective_orders: Array<{ contract: string; trigger_price: string; quantity: string }>;
    };
    expect(body.protective_orders.length, "seed 保护单存在").toBeGreaterThan(0);
    await openTradingDeskTab(page, "protective");
    const rows = page.getByTestId("protective-row");
    await expect(rows).toHaveCount(body.protective_orders.length);
    await shot(page, "U09-protective-precision");
    const prices = page.getByTestId("protective-trigger-price");
    const quantities = page.getByTestId("protective-quantity");
    await expect(prices).toHaveCount(body.protective_orders.length);
    await expect(quantities).toHaveCount(body.protective_orders.length);
    for (let i = 0; i < body.protective_orders.length; i += 1) {
      const raw = body.protective_orders[i];
      const priceText = (await prices.nth(i).innerText()).trim();
      const qtyText = (await quantities.nth(i).innerText()).trim();
      // 小数部分若存在，末位必须非零（"1.00000000" → "1"，"3500.00" → "3,500"）。
      expect(priceText, `${raw.contract} 触发价展示（API=${raw.trigger_price}）`).toMatch(
        /^\d[\d,]*(?:\.\d*[1-9])?$/,
      );
      expect(qtyText, `${raw.contract} 数量展示（API=${raw.quantity}）`).toMatch(/^\d[\d,]*$/);
    }
  });
});
