/** R-17.4/R-17.6：结算记录明细与手动文件导入（真实后端）。
 *
 *  真实浏览器 + 隔离栈真实结算接口/导入接口；不做 page.route mock。
 *  - R-17.4：记录详情展示对账/资金/持仓差异；
 *  - R-17.6：真实 CSV 文件 → import-auto → 记录列表刷新。
 */
import { expect, test } from "@playwright/test";
import { loginWithSeededAccount, shot } from "./ui_acceptance_helpers";

test.describe("结算 R-17.4/R-17.6 记录与导入（真实后端）", () => {
  test.beforeEach(async ({ page }) => {
    await loginWithSeededAccount(page);
  });

  test("R-17.4 结算记录明细展示对账/资金/持仓差异", async ({ page }) => {
    await page.goto("/settlements");
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    const rows = page.getByTestId("settlement-row");
    await expect(rows.first()).toBeVisible();
    const seeded = rows.filter({ hasText: "2026-01-15" });
    await expect(seeded.first()).toBeVisible();
    await seeded.first().click();
    await expect(page.getByText("对账通过").first()).toBeVisible();

    await page.getByText("结算详情（对账差异）").click();
    await expect(page.getByText("结算权益", { exact: true })).toBeVisible();
    await expect(page.getByText("本地持仓", { exact: true })).toBeVisible();
    await expect(page.getByText("结算持仓", { exact: true })).toBeVisible();
    // seed 记录 funds 已解析：摘要隐藏，资金数据只在「结算单资金状况」表格展示。
    await expect(page.getByText("结算单板块", { exact: true })).toBeVisible();
    const funds = page.getByTestId("settlement-section-funds");
    await expect(funds).toContainText("结算单资金状况");
    await expect(funds).toContainText("期末结存");
    await expect(funds).toContainText("1000000");
    await expect(page.getByTestId("settlement-reconcile-cash")).toHaveCount(0);
    await shot(page, "R17.4-record-detail");
  });

  test("R-17.6 手动导入真实 CSV 文件（识别/结果/记录刷新）", async ({ page }) => {
    await page.goto("/settlements");
    await page.getByTestId("settlements-import").click();
    const modal = page.getByTestId("settlements-import-modal");
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("settlements-import-account")).not.toHaveText("未激活交易账号");

    const csv =
      "合约,方向,持仓量,均价,权益,日期,来源\n" +
      "rb2701,LONG,1,3000,1000500.25,2026-01-20,broker\n";
    await modal
      .getByTestId("settlements-import-file-input")
      .setInputFiles({ name: "settlement_20260120.csv", mimeType: "text/csv", buffer: Buffer.from(csv) });
    await expect(modal.getByText(/已读取 \d+ 字符/)).toBeVisible();
    await shot(page, "R17.6-file-picked");

    const imported = page.waitForResponse(
      (r) => r.url().includes("/settlements/import-auto") && r.request().method() === "POST",
    );
    await modal.getByTestId("settlements-import-submit").click();
    const resp = await imported;
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as { imported: number; format: string };
    expect(body.imported).toBe(1);
    await expect(modal.getByTestId("settlements-import-result")).toContainText("导入 1 组");
    await expect(modal.getByTestId("settlements-import-result")).toContainText("1000500.25");
    await shot(page, "R17.6-import-result");
    await modal.getByRole("button", { name: "完成" }).click();

    // 导入后记录列表出现 2026-01-20
    await expect(page.getByTestId("settlement-row").filter({ hasText: "2026-01-20" })).toBeVisible();
    await shot(page, "R17.6-record-list");
  });
});
