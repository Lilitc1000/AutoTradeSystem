/** F-10 人工平仓极简 UI（定向 E2E，交易接口 mock）。
 *
 *  只验证本批前端口径：
 *  - 总览持仓表只读：仅合约/方向/持仓数量/浮盈浮亏 4 列，点击行进入品种详情；
 *  - 平仓只在详情页 OrderPanel：确认后弹窗立即关闭、不阻塞、无 loading/任务/可平量文案；
 *  - 成交后补刷新数量减少、全平后行消失；
 *  - 失败/处理中只 toast（品种 + 剩余手数），DOM/URL 无 task_id。
 */
import { expect, test, type Page } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  type MockHandle,
} from "./e2e_helpers";

const A = mockAccount(101, "E2E-F10-A", true);

async function openDashboard(page: Page, handle?: MockHandle): Promise<MockHandle> {
  await page.setViewportSize({ width: 1280, height: 720 });
  await login(page);
  await page.waitForTimeout(500);
  const mock = handle ?? (await installMock(page, stateWithPosition()));
  await page.goto("/dashboard");
  await expect(page.getByTestId("positions-tab")).toBeVisible({ timeout: 15_000 });
  return mock;
}

function stateWithPosition(quantity = "2") {
  const state = defaultMockState([A]);
  state.positionsByAccount = {
    101: [
      {
        contract: "rb2701",
        direction: "LONG",
        quantity,
        float_pnl: "12.50",
      },
    ],
  };
  return state;
}

/** 总览点击持仓行进入详情——平仓唯一入口在详情页 OrderPanel。 */
async function openClosePanel(page: Page): Promise<void> {
  await page.locator(".n-data-table tbody tr").filter({ hasText: "rb2701" }).click();
  await expect(page).toHaveURL(/\/market\/rb/);
  await expect(page.getByTestId("order-close")).toBeVisible({ timeout: 15_000 });
}

/** 详情页平多 2 手：确认后弹窗立即关闭（F-10，不 await HTTP）。 */
async function confirmClose(page: Page): Promise<void> {
  const qty = page.getByTestId("order-quantity").locator("input");
  await qty.fill("2");
  await qty.blur();
  await page.getByTestId("order-close").click();
  const modal = page.getByTestId("order-confirm-modal");
  await expect(modal).toBeVisible();
  await expect(modal).toContainText("平多");
  await page.getByRole("button", { name: "确认提交" }).click();
  await expect(modal).toBeHidden({ timeout: 1000 });
}

test.describe("F-10 人工平仓异步（无任务 UI）", () => {
  test("总览仅 4 数据列且只读；详情页确认后立即关闭；DOM/URL 无 task_id", async ({ page }) => {
    const mock = await openDashboard(page);
    await expect(page.getByTestId("position-contract")).toBeVisible();

    const positionsTab = page.getByTestId("positions-tab");
    const headers = (await positionsTab.locator(".n-data-table th").allTextContents()).map((text) =>
      text.trim(),
    );
    expect(headers.slice(0, 4)).toEqual(["合约", "方向", "持仓数量", "浮盈浮亏"]);
    for (const forbidden of ["操作", "今/昨", "均价", "最新价", "保证金", "可平量"]) {
      await expect(positionsTab.getByText(forbidden, { exact: true })).toHaveCount(0);
    }
    // 浮盈浮亏直接渲染后端 float_pnl
    await expect(page.getByTestId("position-pnl")).toHaveText("12.50（柜台）");
    // 总览不再有行内平仓按钮
    await expect(page.getByRole("button", { name: "平仓", exact: true })).toHaveCount(0);

    await openClosePanel(page);
    await confirmClose(page);
    expect(mock.state.lastCloseTaskBody).toMatchObject({
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
      quantity: 2,
      price_type: "MARKET",
    });
    // 用户不可见任务信息：只在详情页下单面板/平仓确认框（F-10 无任务区域）内断言，
    // 不用全页 getByText("重试")——页面 SSE 告警本身含“实时连接中断，重试中/立即重试”，
    // 属于实时连接提示，不是平仓 UI。
    const orderPanel = page.locator(".order-panel");
    const closeModal = page.getByTestId("order-confirm-modal");
    for (const forbidden of ["平仓中", "子单", "任务", "可平量"]) {
      await expect(orderPanel.getByText(forbidden)).toHaveCount(0);
    }
    await expect(orderPanel.getByText(/重试/)).toHaveCount(0);
    // 确认框已关闭：即便 DOM 保留，也不得出现任务/重试文案
    await expect(closeModal.getByText(/平仓中|重试|子单|任务|可平量/)).toHaveCount(0);
    const content = await page.content();
    expect(content).not.toContain("e2e-close");
    expect(page.url()).not.toContain("task");

    // 持仓提交后先不变（等后端成交/快照）；回总览只读后端刷新结果
    await page.goto("/dashboard");
    await expect(page.getByTestId("position-quantity")).toHaveText("2");
  });

  test("成交后数量减少、全平后行消失（依赖静默补刷新，不本地扣减）", async ({ page }) => {
    const mock = await openDashboard(page);
    await openClosePanel(page);
    await confirmClose(page);

    // 模拟柜台快照更新：前端只通过 refresh 读后端，不自行扣减
    mock.state.positionsByAccount[101] = [
      { contract: "rb2701", direction: "LONG", quantity: "1", float_pnl: "8.00" },
    ];
    await page.goto("/dashboard");
    await expect(page.getByTestId("position-quantity")).toHaveText("1", { timeout: 3000 });
    await expect(page.getByTestId("position-pnl")).toHaveText("8.00（柜台）");

    mock.state.positionsByAccount[101] = [];
    await page.getByRole("button", { name: "刷新", exact: true }).first().click();
    await expect(page.getByTestId("positions-empty")).toBeVisible({ timeout: 4000 });
  });

  test("后台终态失败：toast 精确为品种 + 剩余手数（5s 自动消失）", async ({ page }) => {
    const mock = await openDashboard(page);
    await openClosePanel(page);
    mock.state.closeTaskDetailStatus = "MANUAL_REQUIRED";
    mock.state.closeTaskResultRemaining = "3";

    await confirmClose(page);
    const toast = page.getByText("rb2701 平仓失败，剩余 3 手");
    await expect(toast).toBeVisible({ timeout: 5000 });
    await expect(toast).toBeHidden({ timeout: 8000 });
    await expect(page.getByText(/task_id|重试次数|子单/)).toHaveCount(0);
  });

  test("重复提交：只提示“平仓处理中”，无第二个任务/无任务详情", async ({ page }) => {
    const mock = await openDashboard(page);
    await openClosePanel(page);
    mock.state.closeTaskPostStatus = 409;
    mock.state.closeTaskPostDetail = {
      detail: {
        code: "CLOSE_TASK_ACTIVE",
        message: "rb2701 平仓处理中",
        context: { contract: "rb2701" },
      },
    };

    await confirmClose(page);
    await expect(page.getByText("rb2701 平仓处理中")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden();
    await expect(page.getByText(/task_id|重试次数|子单|任务状态/)).toHaveCount(0);
  });
});
