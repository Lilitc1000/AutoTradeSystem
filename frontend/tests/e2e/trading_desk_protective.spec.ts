/** R-26 工作台保护单 Tab：旧 /protective-orders 能力迁移后的唯一管理入口。
 *
 *  覆盖：统计条、状态筛选、新建、撤销二次确认、策略维护单只读。
 *  （单腿改价/OCO/触发来源的细节仍由 protective_order_workflow /
 *  protective_trigger_source 迁移用例覆盖。）
 */
import { expect, test, type Page } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  mockProtectiveRow,
  openTradingDeskTab,
  type MockHandle,
} from "./e2e_helpers";

const A = mockAccount(101, "E2E-DESK-PO", true);

async function prepare(page: Page): Promise<MockHandle> {
  await login(page);
  await page.waitForTimeout(800);
  const mock = await installMock(page, defaultMockState([A]));
  mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "2" }];
  mock.state.protectiveOrders = [
    mockProtectiveRow({ id: 1, account_id: 101, contract: "rb2701", status: "ARMED" }),
    mockProtectiveRow({ id: 2, account_id: 101, contract: "rb2702", status: "ARMED", kind: "TAKE_PROFIT" }),
    mockProtectiveRow({ id: 3, account_id: 101, contract: "rb2703", status: "FILLED" }),
    // 策略维护单：只读（可撤销，无改价）
    mockProtectiveRow({ id: 4, account_id: 101, contract: "rb2704", status: "ARMED", instance_id: "sma-1" }),
  ];
  await page.goto("/dashboard");
  await openTradingDeskTab(page, "protective");
  return mock;
}

test.describe("R-26 工作台保护单 Tab", () => {
  test("统计条 + 列表 + 状态筛选", async ({ page }) => {
    await prepare(page);
    await expect(page.getByTestId("protective-total")).toContainText("共 4 条");
    const rows = page.getByTestId("protective-row");
    await expect(rows).toHaveCount(4);

    // 统计按作用域全量：保护中 3（含策略单）、已平仓 1。
    await expect(page.getByTestId("protective-tab").locator(".metric-value").nth(0)).toHaveText("3");
    await expect(page.getByTestId("protective-tab").locator(".metric-value").nth(2)).toHaveText("1");
    // 状态色不得复用涨跌色：已平仓中性灰（closed）、失败 0 中性灰（zero）。
    const metrics = page.getByTestId("protective-tab").locator(".metric-value");
    await expect(metrics.nth(2)).toHaveClass(/closed/);
    await expect(metrics.nth(2)).not.toHaveClass(/up/);
    await expect(metrics.nth(3)).toHaveClass(/zero/);
    await expect(metrics.nth(3)).not.toHaveClass(/down/);

    await page.getByTestId("protective-filter-status").click();
    await page.locator(".n-base-select-option").filter({ hasText: "已平仓" }).click();
    await expect(page.getByTestId("protective-row")).toHaveCount(1);
    await expect(page.getByTestId("protective-row")).toContainText("rb2703");
    await expect(page.getByTestId("protective-total")).toContainText("共 1 条");
  });

  test("新建保护单：弹窗提交后刷新列表", async ({ page }) => {
    const mock = await prepare(page);
    await page.getByTestId("protective-create").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建保护单" });
    await expect(modal).toBeVisible();
    await page.getByTestId("protective-contract").click();
    await page.locator(".n-base-select-option").filter({ hasText: "rb2701" }).click();
    await page.getByTestId("protective-price").locator("input").fill("2900");
    await page.getByTestId("protective-submit").click();
    await expect.poll(() => mock.state.lastProtectiveCreate?.contract).toBe("rb2701");
    await expect(page.getByTestId("protective-total")).toContainText("共 5 条");
  });

  test("撤销二次确认：确认后状态变已撤销", async ({ page }) => {
    await prepare(page);
    const row = page.getByTestId("protective-row").filter({ hasText: "rb2701" });
    await row.getByTestId("protective-cancel").click();
    await expect(page.getByTestId("protective-confirm-summary")).toContainText("撤销保护单");
    await page.getByRole("button", { name: "确认撤销" }).click();
    await expect(row).toContainText("已撤销");
  });

  test("策略维护单只读：无更新入口，可撤销", async ({ page }) => {
    await prepare(page);
    const row = page.getByTestId("protective-row").filter({ hasText: "rb2704" });
    await expect(row).toContainText("策略维护");
    await expect(row.getByTestId("protective-update-price")).toHaveCount(0);
    await expect(row.getByTestId("protective-cancel")).toBeVisible();
  });

  test("类型筛选走服务端 kind：列表/统计/总数为同一集合", async ({ page }) => {
    const mock = await prepare(page);

    await page.getByTestId("protective-filter-kind").click();
    await page.locator(".n-base-select-option").filter({ hasText: "止盈" }).click();

    await expect(page.getByTestId("protective-row")).toHaveCount(1);
    await expect(page.getByTestId("protective-row")).toContainText("rb2702");
    await expect(page.getByTestId("protective-total")).toContainText("共 1 条");
    await expect(page.getByTestId("protective-total")).not.toContainText("当前页");
    // 统计同样按 kind 过滤：只有一条止盈 ARMED。
    await expect(page.getByTestId("protective-tab").locator(".metric-value").nth(0)).toHaveText("1");

    // 列表与统计请求都必须带 kind，且筛选请求从第 1 页开始。
    const kindRequestUrls = () =>
      mock.tradeRequests
        .map((item) => new URL(item))
        .filter(
          (url) =>
            url.pathname === "/api/protective-orders" &&
            url.searchParams.get("kind") === "TAKE_PROFIT",
        );
    await expect.poll(() => kindRequestUrls().length).toBeGreaterThanOrEqual(2);
    expect(kindRequestUrls().every((url) => url.searchParams.get("page") === "1")).toBe(true);
  });

  test("跨页 OCO 组：当前页只有一条腿仍可整组改价", async ({ page }) => {
    await login(page);
    await page.waitForTimeout(800);
    const mock = await installMock(page, defaultMockState([A]));
    mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "2" }];
    const filler = Array.from({ length: 19 }, (_, index) =>
      mockProtectiveRow({
        id: 100 + index,
        account_id: 101,
        contract: `rb28${String(index).padStart(2, "0")}`,
        status: "FILLED",
      }),
    );
    mock.state.protectiveOrders = [
      mockProtectiveRow({ id: 1, account_id: 101, contract: "rb2701", oco_group: "oco-page" }),
      ...filler,
      // 第二页的组腿：列表默认 20/页时不在当前页。
      mockProtectiveRow({
        id: 21,
        account_id: 101,
        contract: "rb2701",
        kind: "TAKE_PROFIT",
        trigger_price: "3100",
        oco_group: "oco-page",
      }),
    ];
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "protective");

    await expect(page.getByTestId("protective-row")).toHaveCount(20);
    await expect(page.getByTestId("protective-total")).toContainText("共 21 条");
    // 同页同组只显示一次入口；跨页只有一条腿时依然显示。
    const entry = page.getByTestId("protective-update-oco");
    await expect(entry).toHaveCount(1);
    await entry.click();

    // 入口点击后按 oco_group 读取完整组（不只依赖当前页）。
    await expect
      .poll(() =>
        mock.tradeRequests.some((item) => {
          const url = new URL(item);
          return (
            url.pathname === "/api/protective-orders" &&
            url.searchParams.get("oco_group") === "oco-page"
          );
        }),
      )
      .toBe(true);
    await expect(page.getByTestId("protective-oco-stop")).toBeVisible();
    await expect(page.getByTestId("protective-oco-take")).toBeVisible();

    await page.getByTestId("protective-oco-stop").locator("input").fill("2890");
    await page.getByTestId("protective-oco-take").locator("input").fill("3110");
    await page.getByTestId("protective-oco-next").click();
    await expect(page.getByTestId("protective-confirm-summary")).toContainText("OCO 组 oco-page");
    await page.getByRole("button", { name: "确认更新" }).click();

    await expect.poll(() => mock.state.ocoPatchCalls).toEqual([
      { group: "oco-page", body: { stop_loss_price: "2890", take_profit_price: "3110" } },
    ]);
  });

  test("OCO 半组 fail-closed：读取后拒绝打开表单，零 PATCH", async ({ page }) => {
    await login(page);
    await page.waitForTimeout(800);
    const mock = await installMock(page, defaultMockState([A]));
    mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "1" }];
    mock.state.protectiveOrders = [
      mockProtectiveRow({ id: 41, account_id: 101, oco_group: "oco-half" }),
    ];
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "protective");

    const entry = page.getByTestId("protective-update-oco");
    await expect(entry).toHaveCount(1);
    await entry.click();

    await expect(page.locator(".n-message").filter({ hasText: "无法更新 OCO 组" })).toBeVisible();
    await expect(page.getByTestId("protective-oco-stop")).toHaveCount(0);
    await expect(page.getByTestId("protective-confirm-modal")).toHaveCount(0);
    expect(mock.state.ocoPatchCalls).toEqual([]);
  });
});
