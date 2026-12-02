/** W12-B / S-03 开仓 + S-04 平仓（定向 E2E，交易接口 mock）。
 *
 *  只验证本批前端行为：
 *  - 确认框 teleport 且 1280×720 首屏完整可见（F-65）；
 *  - 数量 −10/−5/+5/+10 + 直接输入，整数归一（R-07）；
 *  - 三键下单（买开/卖开/平仓）；平仓方向由持仓解析，双边时必须显式选择；
 *  - 无持仓时平仓禁用并说明；提交中禁关闭/重复；失败在确认框内给友好文案与下一步（S-12）；
 *  - 总览持仓只读、点击行进入品种详情（平仓唯一入口在详情页）。
 *
 *  真实下单/平仓链路属外部 BLOCKED（B-002/B-006），不在本 spec 覆盖。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, type MockHandle } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const A = mockAccount(101, "E2E-B-ORDER-A", true);
/** 截图落盘到验收证据目录（容器内 /workspace/backend/...）。 */
const SHOT_DIR = resolveShotDir(process.env.ORDER_CONFIRM_SHOT_DIR, "order-confirm");

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(300);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

function stateWithRb() {
  const state = defaultMockState([A]);
  state.positionsByAccount = {
    101: [{ contract: "rb2701", direction: "LONG", quantity: "2" }],
  };
  return state;
}

async function openSymbol(page: Page, state = stateWithRb()): Promise<MockHandle> {
  await page.setViewportSize({ width: 1280, height: 720 });
  await login(page);
  await page.waitForTimeout(1000);
  const mock = await installMock(page, state);
  await page.goto("/market/rb");
  await expect(page.getByTestId("order-quantity")).toBeVisible({ timeout: 15_000 });
  return mock;
}

test.describe("S-03/S-04 确认框与数量", () => {
  test("确认框在 1280×720 首屏完整可见；数量快捷与整数归一", async ({ page }) => {
    const mock = await openSymbol(page);
    // S-04：首次进入默认市价；S-06：下单面板不再出现移动止损入口
    await expect(page.locator(".op-pt.active")).toHaveText("市价");
    await expect(page.getByText("移动止损")).toHaveCount(0);
    await shot(page, "s03-s04-default-market");
    const qty = page.getByTestId("order-quantity").locator("input");
    await expect(qty).toHaveValue("1");

    // 快捷按钮齐全；初始 1 手时减号禁用
    const labels = (await page.locator(".op-qty button").allTextContents())
      .map((text) => text.trim())
      .filter(Boolean);
    expect(labels).toEqual(["−10", "−5", "+5", "+10"]);
    await expect(page.getByTestId("order-qty-minus10")).toBeDisabled();
    await expect(page.getByTestId("order-qty-minus5")).toBeDisabled();
    await page.getByTestId("order-qty-plus5").click();
    await expect(qty).toHaveValue("6");
    await page.getByTestId("order-qty-minus10").click();
    await expect(qty).toHaveValue("1");

    // 直接输入：小数/0/超上限都归一到正整数
    await qty.fill("3.7");
    await qty.blur();
    await expect(qty).toHaveValue(/^\d+$/);
    await qty.fill("0");
    await qty.blur();
    await expect(qty).toHaveValue("1");
    await qty.fill("5000");
    await qty.blur();
    await expect(qty).toHaveValue("1000");
    await qty.fill("2");
    await qty.blur();
    await expect(qty).toHaveValue("2");

    // 平多确认：确认框完整落在 1280×720 视口内（F-65）
    await page.getByTestId("order-close").click();
    const modal = page.getByTestId("order-confirm-modal");
    await expect(modal).toBeVisible();
    await expect(modal).toContainText("rb2701");
    await expect(modal).toContainText("平多");
    await expect(modal).toContainText("2 手");
    const box = await page.locator(".n-modal").boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.y).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(1280);
    expect(box!.y + box!.height).toBeLessThanOrEqual(720);
    await shot(page, "s03-s04-confirm-in-viewport");

    // 取消不发请求
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();
    expect(mock.state.lastOrderBody).toBeNull();
  });

  test("切换平仓方向沿用当前价型（市价/对价均不重置）", async ({ page }) => {
    const state = defaultMockState([A]);
    state.positionsByAccount = {
      101: [
        { contract: "rb2701", direction: "LONG", quantity: "2" },
        { contract: "rb2701", direction: "SHORT", quantity: "2" },
      ],
    };
    const mock = await openSymbol(page, state);

    // 双边持仓：未选方向时平仓禁用
    const close = page.getByTestId("order-close");
    await expect(close).toBeDisabled();
    await expect(close).toHaveAttribute("title", /请先选择平多\/平空/);

    // 默认市价：选平多后确认摘要显示市价
    await page.getByTestId("order-close-direction-long").click();
    await expect(close).toBeEnabled();
    await expect(close).toHaveAttribute("title", /平多/);
    await close.click();
    const modal = page.getByTestId("order-confirm-modal");
    await expect(modal).toContainText("市价（对手价追单）");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();

    // 切到对价后，平多 → 取消 → 平空仍沿用对价
    await page.locator(".op-pricetypes .op-pt", { hasText: "对价" }).click();
    await expect(page.locator(".op-pricetypes .op-pt.active")).toHaveText("对价");
    await page.getByTestId("order-close-direction-long").click();
    await close.click();
    await expect(modal).toContainText("平多 1 手 @ 2,999.00（对价）");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();

    await page.getByTestId("order-close-direction-short").click();
    await expect(close).toHaveAttribute("title", /平空/);
    await close.click();
    await expect(modal).toContainText("平空 1 手 @ 3,000.00（对价）");
    await page.getByRole("button", { name: "确认提交" }).click();
    await expect.poll(() => mock.state.lastCloseTaskBody).toMatchObject({
      direction: "LONG",
      offset: "CLOSE",
      price_type: "LIMIT",
      limit_price: "3000",
    });
    await expect(modal).toBeHidden({ timeout: 1000 });
    await shot(page, "s04-price-type-persists");
  });

  test("只有多单：平仓自动定向为平多，不显示方向选择", async ({ page }) => {
    await openSymbol(page);
    const close = page.getByTestId("order-close");
    await expect(close).toBeEnabled();
    await expect(close).toHaveAttribute("title", /平多/);
    await expect(page.getByTestId("order-close-direction")).toHaveCount(0);
    await expect(page.getByTestId("order-close-long")).toHaveCount(0);
    await expect(page.getByTestId("order-close-short")).toHaveCount(0);
  });

  test("无持仓：平仓禁用并说明原因", async ({ page }) => {
    const state = defaultMockState([A]);
    state.positionsByAccount = { 101: [] };
    await openSymbol(page, state);
    const close = page.getByTestId("order-close");
    await expect(close).toBeDisabled();
    await expect(close).toHaveAttribute("title", /无可平持仓/);
    // 开仓仍可用（不受平仓方向影响）
    await expect(page.getByTestId("order-open-long")).toBeEnabled();
  });

  test("确认后立即关闭、不等待后端；无 loading/任务/可平量文案", async ({ page }) => {
    await openSymbol(page);
    let release!: () => void;
    const posts: unknown[] = [];
    // 后注册的路由优先：拦 POST 挂起，GET/其它 fallback 给 installMock
    await page.route("**/api/trading/close-tasks", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      posts.push(route.request().postDataJSON());
      await new Promise<void>((resolve) => {
        release = resolve;
      });
      return route.fulfill({
        status: 202,
        json: {
          accepted: true,
          task_id: "e2e-close-hold",
          status: "PENDING",
          plan_state: "PLANNED",
          contract: "rb2701",
          legs: [],
        },
      });
    });

    await page.getByTestId("order-close").click();
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await page.getByRole("button", { name: "确认提交" }).click();

    // F-10：HTTP 未返回，弹窗已关闭；页面不阻塞、无任务态文案
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden({ timeout: 1000 });
    expect(posts.length).toBe(1);
    await expect(page.getByText("平仓中")).toHaveCount(0);
    await expect(page.getByText("可平量")).toHaveCount(0);
    await expect(page.getByTestId("order-close")).toBeEnabled();

    release();
  });

  test("提交失败只 toast（品种 + 剩余手数），不展示 API 原文、不重开弹窗", async ({ page }) => {
    const mock = await openSymbol(page);
    mock.state.closeTaskPostStatus = 400;
    mock.state.closeTaskPostDetail = {
      detail: {
        code: "CLOSE_INSUFFICIENT",
        message: "可平量不足：rb2701 LONG 柜台可平 0 手",
        context: { contract: "rb2701", remaining: "0" },
      },
    };

    await page.getByTestId("order-close").click();
    await page.getByRole("button", { name: "确认提交" }).click();

    await expect(page.getByText("rb2701 平仓失败，剩余 0 手")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden({ timeout: 1000 });
    await expect(page.getByText(/API \/api\/trading/)).toHaveCount(0);
  });
});

test.describe("S-04 总览持仓入口（平仓在详情页）", () => {
  test("总览持仓只读；点击持仓行进入品种详情，由下单面板平仓", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, stateWithRb());
    await page.goto("/dashboard");

    await expect(page.getByTestId("positions-tab")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("position-contract")).toBeVisible();
    // 总览持仓表只有 4 个数据列，不再提供行内“平仓”操作
    const headers = (await page.locator(".n-data-table th").allTextContents()).map((text) =>
      text.trim(),
    );
    // 前 4 列为 4 个数据列；第 5 列是“详情”图标列（不引入行内平仓）。
    expect(headers.slice(0, 4)).toEqual(["合约", "方向", "持仓数量", "浮盈浮亏"]);
    await expect(page.getByRole("button", { name: "平仓", exact: true })).toHaveCount(0);

    // 点击持仓行进入详情；平仓入口在下单面板
    await page.locator(".n-data-table tbody tr").filter({ hasText: "rb2701" }).click();
    await expect(page).toHaveURL(/\/market\/rb/);
    await expect(page.getByTestId("order-close")).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("order-close")).toBeEnabled();
  });
});
