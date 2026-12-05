/** W12-B / S-05 + S-06 定向 E2E（mock 交易接口；真实触发/成交 BLOCKED）。
 *
 *  - S-05：详情页工具栏入口、弹窗不显示账号名、方向只读、无持仓禁建、
 *    越界拦截、OCO 成组创建（两次 POST 同一 oco_group）；
 *  - S-06：ARMED 行更新止损价（二次确认 → PATCH → 成功读回）、失败保留旧值并
 *    提示“未生效”、旧 trailing 行只读可撤、新建弹窗无移动止损入口。
 *
 *  K 线拖线为 canvas 交互，E2E 不覆盖（纯函数边界/对齐由 tests/protective.spec.ts 覆盖）。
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
import { resolveShotDir } from "./shot_dir";

/** 截图落盘到验收证据目录（容器内 /workspace/backend/...）。 */
const SHOT_DIR = resolveShotDir(process.env.PROTECTIVE_SHOT_DIR, "protective-order-workflow");

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(300);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png` });
}

/** K 线拖线 E2E 用 bars：价格范围覆盖触发价与越界区。 */
const BARS_DAY = [
  {
    ts: "2026-11-09T00:00:00",
    open: 2980,
    high: 2995,
    low: 2970,
    close: 2990,
    volume: 800,
    open_interest: 90,
  },
  {
    ts: "2026-11-10T00:00:00",
    open: 2990,
    high: 3015,
    low: 2985,
    close: 3005,
    volume: 1000,
    open_interest: 100,
  },
];

async function installBarsMock(page: Page): Promise<void> {
  await page.route("**/api/market/bars**", async (route) => {
    const url = new URL(route.request().url());
    return route.fulfill({
      json: {
        symbol: url.searchParams.get("symbol") ?? "rb",
        interval: url.searchParams.get("interval") ?? "day",
        bars: BARS_DAY,
        source: "e2e",
      },
    });
  });
}

/** 登录后安装保护单 mock（等待真实 dashboard 请求收尾，避免与 mock 抢路由）。 */
async function installProtectiveMock(
  page: Page,
  configure?: (mock: MockHandle) => void,
): Promise<MockHandle> {
  await page.waitForTimeout(500);
  const mock = await installMock(page, defaultMockState([mockAccount(101, "E2E-MOCK-A", true)]));
  mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "2" }];
  configure?.(mock);
  // mock 安装后整页重载，账号上下文才切到 mock 账号（Tab 切换不重载 store）。
  await page.goto("/dashboard");
  return mock;
}

test.describe("S-06 更新止损价", () => {
  test("二次确认后 PATCH，成功读回新值", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 7, trigger_price: "2900" }),
    );

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toHaveCount(1);
    await page.getByTestId("protective-update-price").click();

    const input = page.getByTestId("protective-update-input").locator("input");
    await input.fill("2910");
    await page.getByTestId("protective-update-next").click();

    // 二次确认：对象 + 动作 + 旧价→新价（V12）
    await expect(page.getByTestId("protective-confirm-summary")).toContainText("2,900 → 2,910");
    await page.getByRole("button", { name: "确认更新" }).click();

    await expect(page.getByTestId("protective-row")).toContainText("2,910");
    expect(mock.state.lastProtectivePatch).toEqual({ trigger_price: "2910" });
    // R-12：单腿改价恰好一次 PATCH 目标单，且不产生 OCO 成组请求。
    expect(mock.state.protectivePatchCalls).toEqual([{ id: 7, body: { trigger_price: "2910" } }]);
    expect(mock.state.ocoPatchCalls).toEqual([]);
  });

  test("PATCH 失败：提示未生效、不展示 API 原文、保留旧值", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 8, trigger_price: "2900" }),
    );
    mock.state.protectivePatchStatus = 422;
    mock.state.protectivePatchDetail = {
      detail: {
        code: "TRIGGER_PRICE_OUT_OF_RANGE",
        message: "多头止损触发价必须≤均价−1tick（均价 3000，tick 1）",
        context: { trigger_price: "3200", avg_price: "3000", tick_size: "1" },
      },
    };

    await openTradingDeskTab(page, "protective");
    await page.getByTestId("protective-update-price").click();
    // 输入前端校验可通过的价格，让 mock PATCH 返回 422 验证失败路径
    await page.getByTestId("protective-update-input").locator("input").fill("2910");
    await page.getByTestId("protective-update-next").click();
    await page.getByRole("button", { name: "确认更新" }).click();

    const error = page.getByTestId("protective-confirm-error");
    await expect(error).toBeVisible();
    await expect(error).toContainText("未生效");
    await expect(error).toContainText("多头止损触发价必须≤均价−1tick");
    await expect(error).toContainText("请按持仓均价调整触发价");
    await expect(error).not.toContainText("API /protective-orders");

    // 取消后列表仍为旧值（失败保留旧值）。改价弹窗的“取消”可能尚在离场动画中，
    // 限定确认框内的取消按钮，避免 strict mode 命中两个“取消”。
    await page
      .locator(".n-modal")
      .filter({ has: page.getByTestId("protective-confirm-modal") })
      .getByRole("button", { name: "取消" })
      .click();
    await expect(page.getByTestId("protective-row")).toContainText("2,900");
  });

  test("旧 trailing 数据只读可撤，无更新入口", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 9, trailing_mode: "TICKS", trail_distance: "20" }),
    );

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-legacy-readonly")).toBeVisible();
    await expect(page.getByTestId("protective-update-price")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "撤销" })).toBeVisible();
  });

  test("新建弹窗不含移动止损入口/参数", async ({ page }) => {
    await login(page);
    await installProtectiveMock(page);

    await openTradingDeskTab(page, "protective");
    await page.getByTestId("protective-create").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新建保护单" });
    await expect(modal).toBeVisible();
    await expect(modal.getByText("移动止损")).toHaveCount(0);
    await expect(modal.getByText("移动距离")).toHaveCount(0);
    // S-05：弹窗不显示账号名
    await expect(modal.getByText("E2E-MOCK-A")).toHaveCount(0);
  });
});

test.describe("S-05 保护单创建（详情页入口）", () => {  test("OCO 成组创建：方向只读、两次 POST 同一组", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);

    await page.goto("/market/rb");
    await page.getByTestId("protective-entry").click();

    const modal = page.locator(".n-modal").filter({ hasText: "新建保护单" });
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("protective-direction")).toHaveText("多头");
    await expect(modal.getByTestId("protective-contract")).toContainText("rb2701");
    // 不显示账号名
    await expect(modal.getByText("E2E-MOCK-A")).toHaveCount(0);

    await modal.getByTestId("protective-oco").click();
    await modal.getByTestId("protective-stop-price").locator("input").fill("2900");
    await modal.getByTestId("protective-take-price").locator("input").fill("3100");
    await modal.getByTestId("protective-submit").click();

    await expect(page.getByText("OCO 保护单已创建")).toBeVisible();
    await expect.poll(() => mock.state.protectiveOrders.length).toBe(2);
    const created = mock.state.protectiveOrders;
    expect(new Set(created.map((row) => row.oco_group)).size).toBe(1);
    expect(created.map((row) => row.kind).sort()).toEqual(["STOP_LOSS", "TAKE_PROFIT"]);
    expect(created.map((row) => row.trigger_price).sort()).toEqual(["2900", "3100"]);
    expect(created.every((row) => row.position_direction === "LONG")).toBe(true);
  });

  test("无持仓禁建：弹窗内提示且提交禁用", async ({ page }) => {
    await login(page);
    await installProtectiveMock(page, (mock) => {
      mock.state.positionsByAccount[101] = [];
    });

    await page.goto("/market/rb");
    await page.getByTestId("protective-entry").click();
    await expect(page.getByTestId("protective-no-position")).toBeVisible();
    await expect(page.getByTestId("protective-submit")).toBeDisabled();
  });

  test("触发价越界：弹窗内拦截，不发出创建请求", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);

    await page.goto("/market/rb");
    await page.getByTestId("protective-entry").click();
    await page.getByTestId("protective-price").locator("input").fill("3500");
    await page.getByTestId("protective-submit").click();

    await expect(page.getByText("多头止损触发价需 ≤ 持仓均价−1tick（2,999）")).toBeVisible();
    expect(mock.state.protectiveOrders).toHaveLength(0);
  });
});

/* ---------------- S-06 撤销二次确认 / OCO 组更新 ---------------- */

test.describe("S-06 撤销与 OCO 组更新", () => {
  test("撤销保护单：居中二次确认含合约/类型/对象，不使用 window.confirm", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 12, quantity: "2" }),
    );
    let nativeDialogs = 0;
    page.on("dialog", async (dialog) => {
      nativeDialogs += 1;
      await dialog.dismiss();
    });

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toHaveCount(1);
    await page.getByTestId("protective-cancel").click();

    const modal = page.getByTestId("protective-confirm-modal");
    await expect(modal).toBeVisible();
    const summary = page.getByTestId("protective-confirm-summary");
    await expect(summary).toContainText("rb2701");
    await expect(summary).toContainText("多头止损");
    await expect(summary).toContainText("2 手");
    expect(nativeDialogs).toBe(0);
    await shot(page, "s06-cancel-confirm");

    await page.getByRole("button", { name: "确认撤销" }).click();
    await expect(modal).toBeHidden();
    await expect(page.getByTestId("protective-row")).toContainText("已撤销");
  });

  test("OCO 组更新成功：一个确认框提交止损/止盈两项", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 21, kind: "STOP_LOSS", trigger_price: "2900", oco_group: "oco-e2e-1" }),
      mockProtectiveRow({ id: 22, kind: "TAKE_PROFIT", trigger_price: "3100", oco_group: "oco-e2e-1" }),
    );

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toHaveCount(2);
    // 同页两腿只显示一次组改价入口（head）。
    await expect(page.getByTestId("protective-update-oco")).toHaveCount(1);
    await page.getByTestId("protective-update-oco").click();
    await expect
      .poll(() =>
        mock.tradeRequests.some((item) => {
          const url = new URL(item);
          return (
            url.pathname === "/api/protective-orders" &&
            url.searchParams.get("oco_group") === "oco-e2e-1"
          );
        }),
      )
      .toBe(true);

    await page.getByTestId("protective-oco-stop").locator("input").fill("2890");
    await page.getByTestId("protective-oco-take").locator("input").fill("3110");
    await page.getByTestId("protective-oco-next").click();

    await expect(page.getByTestId("protective-confirm-summary")).toContainText("OCO 组 oco-e2e-1");
    await expect(page.getByTestId("protective-confirm-summary")).toContainText("止损 2,900 → 2,890");
    await expect(page.getByTestId("protective-confirm-summary")).toContainText("止盈 3,100 → 3,110");
    await shot(page, "s06-oco-confirm");
    await page.getByRole("button", { name: "确认更新" }).click();

    await expect.poll(() => mock.state.lastProtectiveOcoPatch).toEqual({
      stop_loss_price: "2890",
      take_profit_price: "3110",
    });
    // R-12：整组改价只发一次 `/oco/{group}`，不得退化成逐腿 PATCH。
    expect(mock.state.ocoPatchCalls).toEqual([
      { group: "oco-e2e-1", body: { stop_loss_price: "2890", take_profit_price: "3110" } },
    ]);
    expect(mock.state.protectivePatchCalls).toEqual([]);
    await expect(page.getByTestId("protective-row").nth(0)).toContainText("2,890");
    await expect(page.getByTestId("protective-row").nth(1)).toContainText("3,110");
  });

  test("OCO 组更新失败：提示未生效与下一步，保留旧值", async ({ page }) => {
    await login(page);
    const mock = await installProtectiveMock(page);
    mock.state.protectiveOrders.push(
      mockProtectiveRow({ id: 31, kind: "STOP_LOSS", trigger_price: "2900", oco_group: "oco-e2e-2" }),
      mockProtectiveRow({ id: 32, kind: "TAKE_PROFIT", trigger_price: "3100", oco_group: "oco-e2e-2" }),
    );
    mock.state.protectivePatchStatus = 409;
    mock.state.protectivePatchDetail = {
      detail: {
        code: "OCO_NOT_EDITABLE",
        message: "OCO 组内存在非 ARMED 腿，不能整组改价",
        context: { oco_group: "oco-e2e-2" },
      },
    };

    await openTradingDeskTab(page, "protective");
    await page.getByTestId("protective-update-oco").click();
    await page.getByTestId("protective-oco-stop").locator("input").fill("2890");
    await page.getByTestId("protective-oco-next").click();
    await page.getByRole("button", { name: "确认更新" }).click();

    const error = page.getByTestId("protective-confirm-error");
    await expect(error).toBeVisible();
    await expect(error).toContainText("未生效");
    await expect(error).toContainText("OCO 组内存在非 ARMED 腿");
    await expect(error).toContainText("请刷新后确认");
    await expect(error).not.toContainText("API /protective-orders");
    await page
      .locator(".n-modal")
      .filter({ hasText: "确认更新触发价" })
      .getByRole("button", { name: "取消" })
      .click();
    await expect(page.getByTestId("protective-row").nth(0)).toContainText("2,900");
    await expect(page.getByTestId("protective-row").nth(1)).toContainText("3,100");
    // 失败也只发一次成组请求、无逐腿 PATCH；mock 数据未被修改 → 读回旧值。
    expect(mock.state.ocoPatchCalls).toEqual([
      { group: "oco-e2e-2", body: { stop_loss_price: "2890" } },
    ]);
    expect(mock.state.protectivePatchCalls).toEqual([]);
    expect(mock.state.protectiveOrders.find((row) => row.id === 31)?.trigger_price).toBe("2900");
    expect(mock.state.protectiveOrders.find((row) => row.id === 32)?.trigger_price).toBe("3100");
  });
});

/* ---------------- S-05 K 线拖线 / 账号切换 ---------------- */

async function installDetailMock(page: Page, configure?: (mock: MockHandle) => void): Promise<MockHandle> {
  await page.setViewportSize({ width: 1280, height: 720 });
  await login(page);
  await page.waitForTimeout(500);
  const state = defaultMockState([
    mockAccount(101, "E2E-MOCK-A", true),
    mockAccount(102, "E2E-MOCK-B", false),
  ]);
  state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "2" }];
  state.positionsByAccount[102] = [];
  const mock = await installMock(page, state);
  configure?.(mock);
  await installBarsMock(page);
  return mock;
}

async function protectivePoint(
  page: Page,
  id = 7,
  attr = "data-protective-points",
): Promise<{ x: number; y: number; offsetX: number; offsetY: number }> {
  const el = page.locator(".kline-dom");
  await expect(el).toHaveAttribute(attr, new RegExp(`${id}:`), { timeout: 15_000 });
  const raw = (await el.getAttribute(attr)) ?? "";
  const match = new RegExp(`${id}:(\\d+),(\\d+)`).exec(raw);
  if (!match) throw new Error(`保护线 ${id} 坐标缺失（${attr}）：${raw}`);
  const box = await el.boundingBox();
  if (!box) throw new Error("图表坐标不可用");
  return { x: Number(match[1]), y: Number(match[2]), offsetX: box.x, offsetY: box.y };
}

/** 只读保护线（策略维护/旧 trailing）：坐标仅在 data-protective-readonly-points。 */
function readonlyProtectivePoint(page: Page, id: number) {
  return protectivePoint(page, id, "data-protective-readonly-points");
}

async function dragProtectiveLine(page: Page, deltaY: number, id = 7): Promise<void> {
  const point = await protectivePoint(page, id);
  const x = point.offsetX + point.x;
  const y = point.offsetY + point.y;
  await page.mouse.move(x, y);
  await page.waitForTimeout(100);
  await page.mouse.down();
  await page.mouse.move(x, y + deltaY, { steps: 12 });
  await page.mouse.up();
  await page.waitForTimeout(200);
}

/** 拖动只读保护线（策略维护单）：可拖点锚点在 readonly dataset。 */
async function dragReadonlyProtectiveLine(page: Page, deltaY: number, id: number): Promise<void> {
  const point = await readonlyProtectivePoint(page, id);
  const x = point.offsetX + point.x;
  const y = point.offsetY + point.y;
  await page.mouse.move(x, y);
  await page.waitForTimeout(100);
  await page.mouse.down();
  await page.mouse.move(x, y + deltaY, { steps: 12 });
  await page.mouse.up();
  await page.waitForTimeout(200);
}

/** 确认框遮罩会拦截顶栏点击：E2E 直接派发 DOM 事件模拟「其他入口切换账号」，
 *  验证页面在账号变更时关闭弹窗/丢弃旧响应（真实用户路径由切换器单测/手工验收覆盖）。 */
async function domClick(locator: import("@playwright/test").Locator): Promise<void> {
  await locator.evaluate((el) => {
    for (const type of ["mousedown", "mouseup", "click"]) {
      el.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true }));
    }
  });
}

async function switchAccountUnderModal(page: Page, name: string): Promise<void> {
  await domClick(page.getByTestId("account-switcher").locator(".n-base-selection"));
  const option = page.locator(".n-base-select-option").filter({ hasText: name }).first();
  await expect(option).toBeVisible({ timeout: 5_000 });
  await domClick(option);
  await expect(page.getByTestId("account-switcher")).toContainText(name, { timeout: 10_000 });
}

async function expectPointY(page: Page, expected: number, tolerance = 1): Promise<void> {
  await expect
    .poll(async () => (await protectivePoint(page, 7)).y, { timeout: 8_000 })
    .toBeGreaterThanOrEqual(expected - tolerance);
  await expect
    .poll(async () => (await protectivePoint(page, 7)).y, { timeout: 8_000 })
    .toBeLessThanOrEqual(expected + tolerance);
}

test.describe("S-05 K 线拖线与账号切换", () => {
  test("拖线二次确认、取消回弹、越界回弹；亮暗主题", async ({ page }) => {
    const mock = await installDetailMock(page, (handle) => {
      handle.state.protectiveOrders.push(
        mockProtectiveRow({ id: 7, trigger_price: "2990", quantity: "2" }),
      );
    });
    await page.goto("/market/rb");
    await expect(page.getByTestId("protective-entry")).toBeVisible({ timeout: 15_000 });
    const original = await protectivePoint(page, 7);
    await shot(page, "s05-kline-protective-line-dark");

    // 合法向下拖动 → 二次确认（对象 + 动作 + 旧价→新价）
    await dragProtectiveLine(page, 18);
    const modal = page.getByTestId("protective-drag-confirm-modal");
    await expect(modal).toBeVisible();
    await expect(page.getByTestId("protective-drag-confirm-summary")).toContainText("rb2701");
    await expect(page.getByTestId("protective-drag-confirm-summary")).toContainText("止损价：2,990 →");
    await shot(page, "s05-kline-drag-confirm-dark");

    // 取消 → 线回弹到真实价格（先等确认框完全关闭，再切主题，避免遮罩拦截顶栏）
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();
    await expectPointY(page, original.y);

    // 亮色主题下保护线/确认框仍可读（V24）
    await page.locator(".topbar").getByText("暗色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await shot(page, "s05-kline-protective-line-light");
    await dragProtectiveLine(page, 18);
    await expect(modal).toBeVisible();
    await shot(page, "s05-kline-drag-confirm-light");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(modal).toBeHidden();
    await expectPointY(page, original.y);
    await page.locator(".topbar").getByText("亮色", { exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");

    // 越界（多头止损拖到均价上方）→ 禁止确认、提示原因、线回弹
    await dragProtectiveLine(page, -200);
    await expect(page.getByText("多头止损触发价需 ≤ 持仓均价−1tick（2,999）")).toBeVisible();
    await expect(modal).toBeHidden();
    await expectPointY(page, original.y);
    expect(mock.state.lastProtectivePatch).toBeNull();
  });

  test("单腿拖线确认：只 PATCH 目标单一次，零 OCO 成组请求", async ({ page }) => {
    const mock = await installDetailMock(page, (handle) => {
      handle.state.protectiveOrders.push(
        mockProtectiveRow({ id: 7, trigger_price: "2990", quantity: "2" }),
      );
    });
    await page.goto("/market/rb");
    await expect(page.getByTestId("protective-entry")).toBeVisible({ timeout: 15_000 });

    await dragProtectiveLine(page, 18, 7);
    const modal = page.getByTestId("protective-drag-confirm-modal");
    await expect(modal).toBeVisible();
    await page.getByRole("button", { name: "确认更新" }).click();
    await expect(modal).toBeHidden();

    // INV-B4-12：只产生一次 PATCH /{id}，id 为目标腿，不产生 /oco。
    await expect.poll(() => mock.state.protectivePatchCalls.length).toBe(1);
    const call = mock.state.protectivePatchCalls[0];
    expect(call.id).toBe(7);
    expect(call.body).toEqual({ trigger_price: expect.any(String) });
    expect(Number(call.body.trigger_price)).not.toBe(2990);
    expect(mock.state.ocoPatchCalls).toEqual([]);
    // 成功读回：mock 目标行已改为提交价，列表重拉后显示同一值。
    expect(mock.state.protectiveOrders.find((row) => row.id === 7)?.trigger_price).toBe(
      String(call.body.trigger_price),
    );
  });

  test("OCO 两腿同图拖一条：只 PATCH 被拖腿，兄弟腿不变、无成组", async ({ page }) => {
    const mock = await installDetailMock(page, (handle) => {
      handle.state.protectiveOrders.push(
        mockProtectiveRow({
          id: 7,
          kind: "STOP_LOSS",
          trigger_price: "2990",
          quantity: "2",
          oco_group: "oco-drag",
        }),
        mockProtectiveRow({
          id: 8,
          kind: "TAKE_PROFIT",
          trigger_price: "3100",
          quantity: "2",
          oco_group: "oco-drag",
        }),
      );
    });
    await page.goto("/market/rb");
    const chartEl = page.locator(".kline-dom");
    await expect(chartEl).toHaveAttribute("data-protective-lines", "2", { timeout: 15_000 });
    await expect(chartEl).toHaveAttribute("data-protective-points", /(^|;)7:/);
    await expect(chartEl).toHaveAttribute("data-protective-points", /(^|;)8:/);

    // 只拖止损腿：确认后仍只更新该腿，兄弟止盈腿保持 3100。
    await dragProtectiveLine(page, 18, 7);
    const modal = page.getByTestId("protective-drag-confirm-modal");
    await expect(modal).toBeVisible();
    await page.getByRole("button", { name: "确认更新" }).click();
    await expect(modal).toBeHidden();

    await expect.poll(() => mock.state.protectivePatchCalls.length).toBe(1);
    expect(mock.state.protectivePatchCalls[0].id).toBe(7);
    expect(mock.state.ocoPatchCalls).toEqual([]);
    expect(mock.state.protectiveOrders.find((row) => row.id === 8)?.trigger_price).toBe("3100");
    expect(mock.state.protectiveOrders.find((row) => row.id === 8)?.updated_at).toBe(
      "2026-01-01T09:00:00",
    );
  });

  test("策略维护单在 K 线只读：无可拖点、拖拽不弹确认、不发 PATCH；手工单仍可拖", async ({ page }) => {
    const mock = await installDetailMock(page, (handle) => {
      handle.state.protectiveOrders.push(
        // 手工保护单：允许人工改价
        mockProtectiveRow({ id: 7, trigger_price: "2990", quantity: "2" }),
        // 策略维护单：instance_id 非空 → 价格由策略维护
        mockProtectiveRow({
          id: 8,
          trigger_price: "2980",
          quantity: "1",
          instance_id: "strat-rb-1",
        }),
      );
    });
    await page.goto("/market/rb");
    const chartEl = page.locator(".kline-dom");
    // 两条保护线都渲染，但策略单前只出现手工单的可拖锚点
    await expect(chartEl).toHaveAttribute("data-protective-lines", "2", { timeout: 15_000 });
    await expect(chartEl).toHaveAttribute("data-protective-points", /(^|;)7:/, { timeout: 15_000 });
    await expect(chartEl).not.toHaveAttribute("data-protective-points", /8:/);
    await expect(chartEl).toHaveAttribute("data-protective-readonly-points", /8:/);
    await shot(page, "p1-strategy-line-readonly-no-drag-point");

    // 拖策略线：线锁定 → 不弹二次确认、不发 PATCH
    await dragReadonlyProtectiveLine(page, 18, 8);
    const dragModal = page.getByTestId("protective-drag-confirm-modal");
    await expect(dragModal).toBeHidden();
    await page.waitForTimeout(400);
    expect(mock.state.lastProtectivePatch).toBeNull();
    expect(mock.state.protectivePatchCalls).toEqual([]);
    expect(mock.state.ocoPatchCalls).toEqual([]);

    // 手工保护单保持原有拖线流程：弹二次确认，取消后不发 PATCH
    await dragProtectiveLine(page, 18, 7);
    await expect(dragModal).toBeVisible();
    await expect(page.getByTestId("protective-drag-confirm-summary")).toContainText(
      "止损价：2,990 →",
    );
    await shot(page, "p1-manual-line-still-draggable");
    await page.getByRole("button", { name: "取消" }).click();
    await expect(dragModal).toBeHidden();
    expect(mock.state.lastProtectivePatch).toBeNull();
    expect(mock.state.protectivePatchCalls).toEqual([]);
    expect(mock.state.ocoPatchCalls).toEqual([]);

    // 列表同源：策略行没有“更新止损价”，手工行仍有
    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toHaveCount(2);
    await expect(page.getByTestId("protective-update-price")).toHaveCount(1);
    await expect(page.getByTestId("protective-row").filter({ hasText: "策略 strat-rb-1" })).toBeVisible();
  });

  test("账号切换关闭详情页保护单弹窗/拖线确认框，并清空旧保护线", async ({ page }) => {
    await installDetailMock(page, (handle) => {
      handle.state.protectiveOrders.push(
        mockProtectiveRow({ id: 7, trigger_price: "2990", quantity: "2" }),
      );
    });
    await page.goto("/market/rb");
    await expect(page.getByTestId("protective-entry")).toBeVisible({ timeout: 15_000 });

    // 新建保护单弹窗打开时切换账号 → 弹窗关闭
    await page.getByTestId("protective-entry").click();
    const createModal = page.locator(".n-modal").filter({ hasText: "新建保护单" });
    await expect(createModal).toBeVisible();
    await switchAccountUnderModal(page, "E2E-MOCK-B");
    await expect(createModal).toBeHidden();
    await expect
      .poll(async () => (await page.locator(".kline-dom").getAttribute("data-protective-points")) ?? "")
      .toBe("");

    // 切回 A：拖线确认框打开时切换账号 → 确认框关闭、待确认价格清空
    await switchAccountUnderModal(page, "E2E-MOCK-A");
    await expect(page.locator(".kline-dom")).toHaveAttribute("data-protective-points", /7:/, { timeout: 15_000 });
    await dragProtectiveLine(page, 18);
    const dragModal = page.getByTestId("protective-drag-confirm-modal");
    await expect(dragModal).toBeVisible();
    await switchAccountUnderModal(page, "E2E-MOCK-B");
    await expect(dragModal).toBeHidden();
    await expect(page.getByTestId("protective-drag-confirm-summary")).toHaveCount(0);
  });

  test("保护单列表：账号切换关闭新建弹窗，旧账号在途响应不覆盖新账号", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(500);
    const state = defaultMockState([
      mockAccount(101, "E2E-MOCK-A", true),
      mockAccount(102, "E2E-MOCK-B", false),
    ]);
    state.protectiveOrders.push(
      mockProtectiveRow({ id: 41, account_id: 101, contract: "rb2701", symbol: "rb" }),
      mockProtectiveRow({ id: 42, account_id: 102, contract: "hc2701", symbol: "hc" }),
    );
    const mock = await installMock(page, state);
    await page.goto("/dashboard");
    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-row")).toContainText("rb2701");

    // 让 A 的列表请求延迟返回：切换 B 后旧响应必须被 seq 丢弃
    await page.route("**/api/protective-orders?*", async (route) => {
      const url = new URL(route.request().url());
      if (route.request().method() === "GET" && url.searchParams.get("account_id") === "101") {
        await new Promise((resolve) => setTimeout(resolve, 900));
      }
      return route.fallback();
    });
    await page.getByRole("button", { name: "刷新" }).click();
    await page.getByTestId("protective-create").click();
    const createModal = page.locator(".n-modal").filter({ hasText: "新建保护单" });
    await expect(createModal).toBeVisible();

    await switchAccountUnderModal(page, "E2E-MOCK-B");
    await expect(createModal).toBeHidden();
    await expect(page.getByTestId("protective-row")).toContainText("hc2701");
    await page.waitForTimeout(1_200);
    await expect(page.getByTestId("protective-row")).toHaveCount(1);
    await expect(page.getByTestId("protective-row")).toContainText("hc2701");
    await expect(page.getByText("rb2701")).toHaveCount(0);
    expect(mock.state.protectiveOrders).toHaveLength(2);
  });
});
