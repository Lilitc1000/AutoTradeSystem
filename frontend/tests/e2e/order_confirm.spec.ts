/** W12-B / S-03 开仓 + S-04 平仓（定向 E2E，交易接口 mock）。
 *
 *  只验证本批前端行为：
 *  - 确认框 teleport 且 1280×720 首屏完整可见（F-65）；
 *  - 数量 −10/−5/+5/+10 + 直接输入，整数归一（R-07）；
 *  - 平多/平空双入口、可平量为 0 禁用并说明；
 *  - 提交中禁关闭/重复；失败在确认框内给友好文案与下一步（S-12）；
 *  - 总览行内平仓走同一确认框（F-02）。
 *
 *  真实下单/平仓链路属外部 BLOCKED（B-002/B-006），不在本 spec 覆盖。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, type MockHandle } from "./e2e_helpers";

const A = mockAccount(101, "E2E-B-ORDER-A", true);
/** 截图落盘到验收证据目录（容器内 /workspace/backend/...）。 */
const SHOT_DIR = "../backend/data/acceptance/20261110/w12-b-frontend";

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
    await page.getByTestId("order-close-long").click();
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

  test("切换平多/平空沿用当前价型（市价/对价均不重置）", async ({ page }) => {
    const state = defaultMockState([A]);
    state.positionsByAccount = {
      101: [
        { contract: "rb2701", direction: "LONG", quantity: "2" },
        { contract: "rb2701", direction: "SHORT", quantity: "2" },
      ],
    };
    const mock = await openSymbol(page, state);

    // 默认市价：平多确认摘要显示市价
    await page.getByTestId("order-close-long").click();
    const modal = page.getByTestId("order-confirm-modal");
    await expect(modal).toContainText("市价（对手价追单）");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();

    // 切到对价后，平多 → 取消 → 平空仍沿用对价
    await page.locator(".op-pt", { hasText: "对价" }).click();
    await expect(page.locator(".op-pt.active")).toHaveText("对价");
    await page.getByTestId("order-close-long").click();
    await expect(modal).toContainText("平多 1 手 @ 2,999.00（对价）");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();

    await page.getByTestId("order-close-short").click();
    await expect(modal).toContainText("平空 1 手 @ 3,000.00（对价）");
    await page.getByRole("button", { name: "确认提交" }).click();
    await expect.poll(() => mock.state.lastOrderBody).toMatchObject({
      direction: "LONG",
      offset: "CLOSE",
      price_type: "LIMIT",
      limit_price: "3000",
    });
    await expect(modal).toBeHidden({ timeout: 10_000 });
    await shot(page, "s04-price-type-persists");
  });

  test("平空可平量为 0 时禁用并说明原因", async ({ page }) => {
    await openSymbol(page);
    const closeShort = page.getByTestId("order-close-short");
    await expect(closeShort).toBeDisabled();
    await expect(closeShort).toHaveAttribute("title", /可平 空仓为 0/);
    // 平多可用
    await expect(page.getByTestId("order-close-long")).toBeEnabled();
  });

  test("提交中禁止关闭/重复提交", async ({ page }) => {
    await openSymbol(page);
    let release!: () => void;
    const posts: unknown[] = [];
    // 后注册的路由优先：拦 POST 挂起，GET/其它 fallback 给 installMock
    await page.route("**/api/trading/orders", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      posts.push(route.request().postDataJSON());
      await new Promise<void>((resolve) => {
        release = resolve;
      });
      return route.fulfill({ json: { plans: [] } });
    });

    await page.getByTestId("order-close-long").click();
    await page.getByRole("button", { name: "确认提交" }).click();
    await expect.poll(() => posts.length).toBe(1);

    // 提交中再次点击确认/Esc：不得重复请求，也不得关闭；取消按钮禁用
    await page.getByRole("button", { name: "确认提交" }).click();
    await page.keyboard.press("Escape");
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await expect(page.getByRole("button", { name: "取消" })).toBeDisabled();
    expect(posts.length).toBe(1);

    release();
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden({ timeout: 10_000 });
  });

  test("提交失败：错误在确认框内，给下一步且不展示 API 原文", async ({ page }) => {
    const mock = await openSymbol(page);
    mock.state.orderPostStatus = 409;
    mock.state.orderPostDetail = "柜台同步中/快照不可用（snapshot_stale），已拒绝平仓";

    await page.getByTestId("order-close-long").click();
    await page.getByRole("button", { name: "确认提交" }).click();

    const error = page.getByTestId("order-confirm-error");
    await expect(error).toBeVisible();
    await expect(error).toContainText("柜台同步中");
    await expect(error).toContainText("请稍候刷新持仓后重试");
    // 失败保留确认框与真实状态；不出现 API 原文
    await expect(page.getByTestId("order-confirm-modal")).toBeVisible();
    await expect(page.getByText(/API \/api\/trading/)).toHaveCount(0);
  });
});

test.describe("S-04 总览行内平仓（F-02）", () => {
  test("行内平仓走同一确认框，确认后按持仓方向提交", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(1000);
    const mock = await installMock(page, stateWithRb());
    await page.goto("/dashboard");

    await expect(page.getByText("当前持仓", { exact: true })).toBeVisible({ timeout: 15_000 });
    await page.getByRole("button", { name: "平仓", exact: true }).click();

    const modal = page.getByTestId("order-confirm-modal");
    await expect(modal).toBeVisible();
    await expect(modal).toContainText("平多");
    await expect(modal).toContainText("rb2701");
    await expect(modal).toContainText("2 手");

    await page.getByRole("button", { name: "确认平仓" }).click();
    await expect.poll(() => mock.state.lastOrderBody).not.toBeNull();
    expect(mock.state.lastOrderBody).toMatchObject({
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
      quantity: 2,
      price_type: "MARKET",
    });
    await expect(modal).toBeHidden({ timeout: 10_000 });
  });
});
