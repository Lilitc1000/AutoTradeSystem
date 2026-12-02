/** F-22/F-25/F-53 + U-12/U-13/U-14：策略列表/详情/删除（真实后端）。
 *
 *  - F-22：详情「刷新」真实重拉 GET /api/strategies/{id}；
 *  - F-25：历史版本文本只读预览（CodeMirror）；
 *  - F-53：删除确认 → DELETE → 列表移除；
 *  - U-12/U-13/U-14：状态/类型用中文，不暴露 STOPPED/USER 枚举。
 *  临时策略在 finally 中删除，避免污染隔离库。
 */
import { expect, test } from "@playwright/test";
import {
  createTempCodeStrategy,
  deleteTempStrategy,
  loginWithSeededAccount,
  shot,
} from "./ui_acceptance_helpers";

test.describe("策略 F-22/F-25/F-53 + U-12/U-13/U-14（真实后端）", () => {
  test.beforeEach(async ({ page }) => {
    await loginWithSeededAccount(page);
  });

  test("列表中文文案 + 详情刷新 + 版本代码预览 + 删除策略", async ({ page }) => {
    const { name, strategyId: sid } = await createTempCodeStrategy(page);

    try {
      await page.goto("/strategies");
      const row = page.getByTestId("strategy-item").filter({ hasText: name });
      await expect(row).toBeVisible();
      // U-12 状态中文、U-14 类型中文（不暴露 USER/STOPPED）
      await expect(row).toContainText("已停止");
      await expect(row).toContainText("用户策略");
      await expect(row).not.toContainText("STOPPED");
      await shot(page, "U12-U14-list-labels");

      // F-22：进入详情后点“刷新”应重新请求详情
      const detailRequests: string[] = [];
      page.on("request", (req) => {
        if (new URL(req.url()).pathname === `/api/strategies/${sid}`) detailRequests.push(req.url());
      });
      await row.click();
      await expect(page).toHaveURL(new RegExp(`/strategies/${sid}`));
      await expect(page.getByTestId("strategy-kind")).toBeVisible();
      const before = detailRequests.length;
      const refreshResp = page.waitForResponse(
        (r) => new URL(r.url()).pathname === `/api/strategies/${sid}`,
      );
      await page.getByRole("button", { name: "刷新", exact: true }).click();
      expect((await refreshResp).ok()).toBeTruthy();
      await expect.poll(() => detailRequests.length).toBeGreaterThan(before);

      // F-25：版本“代码”只读预览（前端直接用详情内的版本快照，不打新接口）
      await page.getByTestId("version-code-preview").first().click();
      const codePreview = page.getByTestId("version-code-content");
      await expect(codePreview).toBeVisible();
      // R-01：预览已由 textarea 换成 CodeMirror，文本在 .cm-content 内。
      await expect(codePreview.locator(".cm-editor")).toBeVisible();
      await expect(codePreview.locator(".cm-content")).toContainText("class Demo");
      await shot(page, "F25-version-code-preview");
      await page.getByRole("button", { name: "关闭" }).last().click();

      // F-53：删除策略（确认弹窗 → 回列表 → 列表不再出现）
      await page.getByRole("button", { name: "删除策略" }).click();
      const dialog = page.getByTestId("confirm-dialog");
      await expect(dialog).toBeVisible();
      await shot(page, "F53-delete-confirm");
      const deleted = page.waitForResponse(
        (r) => new URL(r.url()).pathname === `/api/strategies/${sid}` && r.request().method() === "DELETE",
      );
      await page.getByTestId("confirm-accept").click();
      expect((await deleted).ok()).toBeTruthy();
      await expect(page).toHaveURL(/\/strategies$/);
      await expect(page.getByTestId("strategy-item").filter({ hasText: name })).toHaveCount(0);
      await shot(page, "F53-deleted-list");
    } finally {
      // 兜底：测试失败时清理临时策略
      await deleteTempStrategy(page, sid);
    }
  });
});
