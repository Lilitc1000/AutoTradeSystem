/** R-17.5：结算「权益」Tab 日期预设/自定义切换（真实后端）。
 *
 *  真实浏览器 + 隔离栈真实结算接口；不做 page.route mock。
 *  断言预设/自定义区间都发出带 start/end 的 equity-curve 请求。
 */
import { expect, test } from "@playwright/test";
import { loginWithSeededAccount, shot } from "./ui_acceptance_helpers";

test.describe("结算 R-17.5 权益日期范围（真实后端）", () => {
  test.beforeEach(async ({ page }) => {
    await loginWithSeededAccount(page);
  });

  test("权益 Tab 日期预设/自定义切换发出带区间的真实请求", async ({ page }) => {
    const requests: string[] = [];
    page.on("request", (req) => {
      if (req.url().includes("/settlements/equity-curve")) requests.push(req.url());
    });
    const resp = page.waitForResponse((r) =>
      r.url().includes("/settlements/equity-curve"),
    );
    await page.goto("/settlements");
    expect((await resp).ok()).toBeTruthy();
    await expect(page.getByTestId("settlements-range")).toBeVisible();
    expect(requests.length).toBeGreaterThan(0);
    expect(requests[0]).toContain("account_id=");
    expect(requests[0]).not.toContain("start=");
    await shot(page, "R17.5-equity-all");

    // 近 1 月：必须带 start/end
    const monthResp = page.waitForResponse(
      (r) => r.url().includes("/settlements/equity-curve") && r.url().includes("start="),
    );
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "近 1 月" }).first().click();
    expect((await monthResp).ok()).toBeTruthy();
    const monthUrl = requests[requests.length - 1];
    expect(monthUrl).toMatch(/start=\d{4}-\d{2}-\d{2}/);
    expect(monthUrl).toMatch(/end=\d{4}-\d{2}-\d{2}/);
    await shot(page, "R17.5-equity-1m");

    // 近 3 月：区间起点变化
    const threeResp = page.waitForResponse(
      (r) => r.url().includes("/settlements/equity-curve") && r.url().includes("start="),
    );
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "近 3 月" }).first().click();
    expect((await threeResp).ok()).toBeTruthy();
    const threeUrl = requests[requests.length - 1];
    expect(threeUrl).not.toBe(monthUrl);

    // 自定义：出现 daterange 控件，填起止日期后发出带自定义区间的请求
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "自定义" }).first().click();
    await expect(page.locator(".n-date-picker").first()).toBeVisible();
    await shot(page, "R17.5-equity-custom-controls");

    const customResp = page.waitForResponse(
      (r) =>
        r.url().includes("/settlements/equity-curve") &&
        r.url().includes("start=") &&
        r.url().includes("end="),
    );
    const pickerInputs = page.locator(".n-date-picker input");
    await pickerInputs.nth(0).click();
    const panel = page.locator(".n-date-panel").last();
    await expect(panel).toBeVisible();
    // 全局 locale=zhCN：面板星期标题与确认按钮为中文（此前是 Su/Confirm）。
    // daterange 是双月面板，每个面板各有一行星期标题。
    const weekdays = panel.locator(".n-date-panel-weekdays").first();
    await expect(weekdays).toContainText("一");
    await expect(weekdays).not.toContainText("Su");
    const dayCells = panel.locator(".n-date-panel-date:not(.n-date-panel-date--excluded)");
    await dayCells.filter({ hasText: /^1$/ }).first().click();
    await dayCells.filter({ hasText: /^20$/ }).first().click();
    // locale 只换组件内置文案，不改变日期输入值与请求参数格式。
    await expect(pickerInputs.nth(0)).toHaveValue(/\d{4}-\d{2}-\d{2}/);
    await expect(pickerInputs.nth(1)).toHaveValue(/\d{4}-\d{2}-\d{2}/);
    // Naive daterange 默认带确认动作，点击后提交自定义区间（中文「确认」）。
    await page.getByRole("button", { name: "确认", exact: true }).last().click();
    expect((await customResp).ok()).toBeTruthy();
    const customUrl = requests[requests.length - 1];
    expect(customUrl).toMatch(/start=\d{4}-\d{2}-\d{2}/);
    expect(customUrl).toMatch(/end=\d{4}-\d{2}-\d{2}/);
    // 自定义区间与预设区间不同
    expect(customUrl).not.toBe(threeUrl);
    await shot(page, "R17.5-equity-custom-range");
  });
});
