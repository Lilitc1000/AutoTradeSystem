/** CTP-E 真实 UI lane：真实登录 + 真实后端 + 真实行情/CTP bar 来源徽标。
 *
 *  只读页面，不做交易写操作；凭据由 E2E_USERNAME/E2E_PASSWORD 提供，缺失则 skip。
 *  运行：E2E_ALLOW_PRODUCTION=1 E2E_BASE_URL=http://frontend:8673 \
 *        E2E_USERNAME=... E2E_PASSWORD=... \
 *        bash scripts/test/run_e2e_real.sh npx playwright test tests/e2e/ctp_e_real.spec.ts
 */
import { expect, test } from "@playwright/test";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { login } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SYMBOL = process.env.MARKET_BAR_SOURCE_SYMBOL || "rb";
const OUT_DIR = resolveShotDir(process.env.MARKET_BAR_SOURCE_REAL_SHOT_DIR, "market-bar-source-real");

test.describe("CTP-E 真实 UI bar 来源 @ctp", () => {
  test("真实行情页显示 bar 来源徽标并留证", async ({ page }) => {
    await login(page);
    await page.goto(`/market/${SYMBOL}`);
    // 默认日线是“历史”源；切到 1 分实时周期再验 CTP/TQ 来源徽标。
    await page.getByRole("button", { name: "1分" }).click();
    const badge = page.getByTestId("bar-source-badge");
    await expect(badge).toBeVisible({ timeout: 30_000 });
    const tag = page.getByTestId("bar-source-tag");
    await expect(tag).toBeVisible();
    // 等实时 bar/SSE 把“历史”源切到真实 CTP 或 TQ；最多等 45s。
    await expect
      .poll(async () => ((await tag.textContent()) || "").trim(), {
        timeout: 45_000,
        intervals: [500, 1000, 2000],
      })
      .not.toBe("历史 K 线");
    const sourceText = ((await tag.textContent()) || "").trim();
    expect(sourceText.length).toBeGreaterThan(0);

    mkdirSync(OUT_DIR, { recursive: true });
    await page.screenshot({
      path: join(OUT_DIR, `market-bar-source-real-${SYMBOL}-1440.png`),
      fullPage: true,
    });
    writeFileSync(
      join(OUT_DIR, `market-bar-source-real-${SYMBOL}.json`),
      JSON.stringify(
        {
          symbol: SYMBOL,
          url: page.url(),
          source_text: sourceText,
          captured_at: new Date().toISOString(),
        },
        null,
        2,
      ),
      "utf-8",
    );
  });
});
