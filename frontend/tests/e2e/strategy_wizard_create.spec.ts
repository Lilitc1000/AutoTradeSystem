/** B8-D 新建策略向导（真实后端契约）：常用预设 / 自定义代码 / 常用模板。
 *
 *  不 mock 策略 API；走真实 `POST /api/strategies`：
 *  - 常用预设：mode=IR + plan + ir；
 *  - 自定义：mode=CODE + plan + source_code + code.entrypoints；
 *  - 模板：template_key，由后端自动生成 PLAN（kind=CODE，plan_source=form_generated）。
 *
 *  每个用例结束按 URL 中的 strategy_id 调 DELETE 清理，避免污染开发库；
 *  创建后不启动实例，删除不会被实例/回测阻塞。
 */

import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

test.describe("新建策略向导（真实后端）", () => {
  test.setTimeout(120_000);

  async function openWizard(page: Page, name: string): Promise<void> {
    await page.goto("/strategies/new");
    await expect(page.getByTestId("wizard-name")).toBeVisible();
    await page.getByTestId("wizard-name").locator("input").fill(name);
    // 品种树走真实 instruments；等默认品种（散户高/中）出现再进入下一步。
    await expect(page.getByTestId("wizard-instruments")).toBeVisible();
    await expect(
      page.getByTestId("wizard-instruments").locator(".n-tag").first(),
    ).toBeVisible({ timeout: 30_000 });
  }

  async function submitAndGetId(page: Page, nextClicks = 2): Promise<string> {
    for (let index = 0; index < nextClicks; index += 1) {
      await page.getByTestId("wizard-next").click();
    }
    await expect(page.getByTestId("wizard-submit")).toBeVisible();
    await page.getByTestId("wizard-submit").click();
    await page.waitForURL(
      (url) => /^\/strategies\/[^/]+$/.test(url.pathname) && url.pathname !== "/strategies/new",
      { timeout: 30_000 },
    );
    const path = new URL(page.url()).pathname;
    const id = decodeURIComponent(path.split("/").filter(Boolean).pop() ?? "");
    expect(id).not.toBe("");
    expect(id).not.toBe("new");
    return id;
  }

  async function cleanup(page: Page, strategyId: string): Promise<void> {
    const resp = await page.request.delete(`/api/strategies/${encodeURIComponent(strategyId)}`);
    expect(resp.status(), `删除测试策略 ${strategyId}`).toBeLessThan(300);
  }

  /** seed_e2e_user 会为用户播种一份默认模板副本；同模板只能有一份，先删掉它。 */
  async function removeSeededTemplateCopy(page: Page): Promise<void> {
    const resp = await page.request.get("/api/strategies");
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as {
      strategies: { strategy_id: string; source_template_key?: string | null }[];
    };
    for (const item of body.strategies.filter((row) => row.source_template_key)) {
      const del = await page.request.delete(
        `/api/strategies/${encodeURIComponent(item.strategy_id)}`,
      );
      expect(del.status(), `删除 seed 模板副本 ${item.strategy_id}`).toBeLessThan(300);
    }
  }

  test("常用预设：创建 IR 策略并显示 PLAN/规则", async ({ page }) => {
    await login(page);
    const name = `E2E 常用预设 ${Date.now()}`;
    await openWizard(page, name);

    const id = await submitAndGetId(page);
    try {
      await expect(page.getByTestId("strategy-kind")).toContainText("IR 规则");
      await expect(page.getByText(/PLAN v1/)).toBeVisible();
      await expect(page.getByTestId("strategy-rules")).toBeVisible();
      // P-31：规则卡动作复用 IR 的 lots 映射，与状态机表格一致显示「按风险」。
      const ruleCard = page.getByTestId("rule-card-main");
      await expect(ruleCard).toBeVisible();
      await expect(ruleCard).toContainText("开多（按风险）");
      await expect(ruleCard).not.toContainText("undefined");
    } finally {
      await cleanup(page, id);
    }
  });

  test("自定义代码：创建 CODE 策略（PLAN + entrypoints + source_code）", async ({ page }) => {
    await login(page);
    const name = `E2E 自定义 ${Date.now()}`;
    await openWizard(page, name);

    await page
      .locator(".n-radio-button")
      .filter({ hasText: "自定义策略" })
      .click();
    await page.getByTestId("wizard-next").click();
    await expect(page.locator(".cm-editor")).toBeVisible({ timeout: 30_000 });

    const id = await submitAndGetId(page, 1);
    try {
      await expect(page.getByTestId("strategy-kind")).toContainText("自定义代码");
      await expect(page.getByText(/PLAN v1/)).toBeVisible();
    } finally {
      await cleanup(page, id);
    }
  });

  test("常用模板：解除阻断，后端自动生成 PLAN", async ({ page }) => {
    await login(page);
    const name = `E2E 模板 ${Date.now()}`;
    await removeSeededTemplateCopy(page);
    await openWizard(page, name);

    await page.getByTestId("wizard-common-source").locator(".n-base-selection").click();
    const option = page.locator(".n-base-select-option").filter({ hasText: "模板 ·" }).first();
    await expect(option).toBeVisible();
    await option.click();
    await expect(page.getByText("模板策略由服务端自动生成")).toBeVisible();

    const id = await submitAndGetId(page);
    try {
      await expect(page.getByTestId("strategy-kind")).toContainText("自定义代码");
      await expect(page.getByText(/PLAN v1/)).toBeVisible();
      await expect(page.getByTestId("strategy-rules").getByText("表单生成")).toBeVisible();
    } finally {
      await cleanup(page, id);
    }
  });
});
