/** W12-A / S-01 当前挂单卡 + 撤单 / 改价改量（定向 E2E，交易接口全 mock）。
 *
 *  只验证前端行为与契约消费：
 *  - 只显示 `orders?open=true` 的活动单，成交动态不混入挂单/撤单；
 *  - 撤单二次确认 → 轮询至 CANCELLED；超时只提示刷新、不重发；
 *  - 改价/改量入口仅 manual + PENDING/SUBMITTED + LIMIT，二次确认后调 C05；
 *  - 504/502 使用补偿文案；账号切换后挂单跟随，无 active 显示空态。
 *
 *  真实柜台撤单/改单链路属外部 BLOCKED（无活跃撮合），不在本 spec 覆盖。
 */
import { expect, test, type Page } from "@playwright/test";
import {
  defaultMockState,
  installMock,
  login,
  mockAccount,
  openTradingDeskTab,
  switchViaTopBar,
} from "./e2e_helpers";

const A = mockAccount(101, "E2E-OPEN-A", true);
const B = mockAccount(102, "E2E-OPEN-B", false);

interface MockOrder {
  id: number;
  order_id: string;
  instance_id: string;
  signal_id: string | null;
  contract: string;
  symbol: string;
  direction: "LONG" | "SHORT";
  offset: string;
  quantity: string;
  price_type: "LIMIT" | "MARKET";
  limit_price: string | null;
  status: "PENDING" | "SUBMITTED" | "PARTIAL" | "FILLED" | "CANCELLED" | "REJECTED";
  filled_quantity: string;
  avg_fill_price: string | null;
  reject_reason: string | null;
  created_at: string;
  updated_at: string;
}

function order(
  id: number,
  contract: string,
  overrides: Partial<MockOrder> = {},
): MockOrder {
  return {
    id,
    order_id: `ORD-${contract}`,
    instance_id: "manual",
    signal_id: `sig-${id}`,
    contract,
    symbol: contract.replace(/[0-9]/g, ""),
    direction: "LONG",
    offset: "OPEN",
    quantity: "2",
    price_type: "LIMIT",
    limit_price: "3000",
    status: "SUBMITTED",
    filled_quantity: "0",
    avg_fill_price: null,
    reject_reason: null,
    created_at: "2026-11-10T09:30:00+08:00",
    updated_at: "2026-11-10T09:30:00+08:00",
    ...overrides,
  };
}

const DEFAULTS: Record<number, MockOrder[]> = {
  101: [
    order(1, "rb2701"),
    // 策略单：只允许撤单，不提供改价/改量入口
    order(2, "cu2701", { instance_id: "sma-1", status: "PENDING" }),
    // 部分成交：只能撤单（D-B1-3）
    order(3, "ag2701", { status: "PARTIAL", quantity: "3", filled_quantity: "1" }),
    // 终态单不得出现在当前挂单卡
    order(4, "al2701", { status: "FILLED", filled_quantity: "2" }),
  ],
  102: [order(11, "zn2701", { direction: "SHORT", offset: "CLOSE" })],
};

interface OrdersMockState {
  orders: Record<number, MockOrder[]>;
  openRequests: string[];
  cancelCalls: string[];
  amendCalls: Array<{ orderId: string; body: Record<string, unknown> }>;
  /** 撤单接口 202 但柜台状态不变（模拟回报超时）。 */
  stallCancel: boolean;
  /** 挂单 GET 延迟（验证首次加载态，不先闪“暂无挂单”）。 */
  openDelayMs: number;
  cancelStatus: number | null;
  cancelDetail: string;
  amendStatus: number | null;
  /** P2-18：按后端错误码注入失败语义；缺省按状态码映射。 */
  amendCode: string | null;
}

async function installOrdersMock(page: Page): Promise<OrdersMockState> {
  const state: OrdersMockState = {
    orders: structuredClone(DEFAULTS),
    openRequests: [],
    cancelCalls: [],
    amendCalls: [],
    stallCancel: false,
    openDelayMs: 0,
    cancelStatus: null,
    cancelDetail: "",
    amendStatus: null,
    amendCode: null,
  };

  await page.route("**/api/trading/orders**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const accountId = Number(url.searchParams.get("account_id"));

    const cancelMatch = /^\/api\/trading\/orders\/([^/]+)\/cancel$/.exec(path);
    if (cancelMatch && req.method() === "POST") {
      const orderId = cancelMatch[1];
      state.cancelCalls.push(orderId);
      if (state.cancelStatus !== null) {
        return route.fulfill({
          status: state.cancelStatus,
          json: { detail: state.cancelDetail },
        });
      }
      if (!state.stallCancel) {
        for (const rows of Object.values(state.orders)) {
          const row = rows.find((item) => item.order_id === orderId);
          if (row) row.status = "CANCELLED";
        }
      }
      return route.fulfill({
        status: 202,
        json: { accepted: true, order_id: orderId, account_id: accountId, status: "SUBMITTED" },
      });
    }

    const amendMatch = /^\/api\/trading\/orders\/([^/]+)\/amend$/.exec(path);
    if (amendMatch && req.method() === "POST") {
      const orderId = amendMatch[1];
      state.amendCalls.push({
        orderId,
        body: (req.postDataJSON() as Record<string, unknown>) ?? {},
      });
      if (state.amendStatus !== null) {
        return route.fulfill({
          status: state.amendStatus,
          json: {
            detail: {
              code:
                state.amendCode ??
                (state.amendStatus === 504 ? "CANCEL_NOT_CONFIRMED" : "REPLACE_FAILED"),
              message: "mock amend failure",
              context: {},
            },
          },
        });
      }
      // 成功语义 = 撤单 + 重下：旧单转 CANCELLED，新单按目标总量/新价进入活动列表。
      const amendBody = (state.amendCalls.at(-1)?.body ?? {}) as {
        limit_price?: string;
        quantity?: number;
      };
      let replaced: MockOrder | null = null;
      for (const rows of Object.values(state.orders)) {
        const index = rows.findIndex((item) => item.order_id === orderId);
        if (index < 0) continue;
        const old = rows[index];
        rows[index] = { ...old, status: "CANCELLED" };
        const quantity =
          typeof amendBody.quantity === "number" ? amendBody.quantity : Number(old.quantity);
        const price =
          typeof amendBody.limit_price === "string" ? amendBody.limit_price : old.limit_price;
        replaced = {
          ...old,
          id: old.id + 1000,
          order_id: `ORD-AMEND-${old.contract}`,
          signal_id: `sig-amend-${old.contract}`,
          quantity: String(quantity),
          limit_price: price,
          status: "SUBMITTED",
          filled_quantity: "0",
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        };
        rows.unshift(replaced);
      }
      return route.fulfill({
        status: 202,
        json: {
          accepted: true,
          old_order_id: orderId,
          cancel_status: "CANCELLED",
          remaining_quantity: replaced?.quantity ?? "0",
          new_signal_id: replaced?.signal_id ?? "manual-new",
          price_type: "LIMIT",
          limit_price: replaced?.limit_price ?? null,
          account_id: accountId,
        },
      });
    }

    if (path === "/api/trading/orders" && req.method() === "GET") {
      const open = url.searchParams.get("open") === "true";
      if (open && state.openDelayMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, state.openDelayMs));
      }
      if (open) state.openRequests.push(url.toString());
      const rows = (state.orders[accountId] ?? []).map((row) => ({ ...row }));
      const active = rows.filter(
        (row) =>
          ["PENDING", "SUBMITTED", "PARTIAL"].includes(row.status) &&
          Number(row.filled_quantity) < Number(row.quantity),
      );
      return route.fulfill({
        json: { orders: open ? active : rows, account_id: accountId, aggregate: false },
      });
    }

    // 其余（下单 POST 等）交回 e2e_helpers 的通用 mock
    return route.fallback();
  });

  return state;
}

/** 登录后等真实 dashboard 请求收尾，再装 mock 并重载（同 w3 spec）。 */
async function openDashboardWithMock(page: Page): Promise<OrdersMockState> {
  await login(page);
  await page.waitForTimeout(1000);
  await installMock(page, defaultMockState([A, B]));
  const state = await installOrdersMock(page);
  await page.goto("/dashboard");
  await openTradingDeskTab(page, "open-orders");
  return state;
}

test.describe("S-01 当前挂单卡", () => {
  test("首次加载显示区域加载态，不先闪“暂无挂单”", async ({ page }) => {
    await login(page);
    await page.waitForTimeout(1000);
    await installMock(page, defaultMockState([A, B]));
    const state = await installOrdersMock(page);
    state.openDelayMs = 2000;

    await page.goto("/dashboard");
    await openTradingDeskTab(page, "open-orders");
    await expect(page.getByTestId("open-orders-loading")).toBeVisible();
    await expect(page.getByTestId("open-orders-empty")).toHaveCount(0);

    await expect(page.getByTestId("open-orders-tab")).toContainText("rb2701", { timeout: 10_000 });
    await expect(page.getByTestId("open-orders-loading")).toHaveCount(0);
  });

  test("只显示活动单并展示完整字段；成交动态不混入挂单/撤单", async ({ page }) => {
    const state = await openDashboardWithMock(page);

    await expect(page.getByTestId("open-orders-total")).toContainText("共 3 条");
    for (const contract of ["rb2701", "cu2701", "ag2701"]) {
      await expect(page.getByTestId("open-orders-tab")).toContainText(contract);
    }
    // FILLED 终态单不在挂单卡
    await expect(page.getByTestId("open-orders-tab")).not.toContainText("al2701");

    // 字段：方向/开平/价格/数量/已成交/状态/时间
    await expect(page.getByTestId("open-orders-tab")).toContainText("多");
    await expect(page.getByTestId("open-orders-tab")).toContainText("开仓");
    await expect(page.getByTestId("open-orders-tab")).toContainText("3,000.00");
    await expect(page.getByTestId("open-orders-tab")).toContainText("部分成交");
    for (const title of ["合约", "方向", "开平", "价格", "数量", "已成交", "状态", "柜台时间", "本地接收时间"]) {
      await expect(page.getByTestId("open-orders-tab")).toContainText(title);
    }

    // 改价/改量入口：仅 manual 活动限价单；策略单/PARTIAL 没有入口
    await expect(page.getByTestId("order-amend-ORD-rb2701")).toBeVisible();
    await expect(page.getByTestId("order-amend-ORD-cu2701")).toHaveCount(0);
    await expect(page.getByTestId("order-amend-ORD-ag2701")).toHaveCount(0);
    // 撤单对全部活动单开放
    await expect(page.getByTestId("order-cancel-ORD-cu2701")).toBeVisible();
    await expect(page.getByTestId("order-cancel-ORD-ag2701")).toBeVisible();

    // 后端 open 过滤：请求必须带 open=true + 当前账号
    expect(state.openRequests.length).toBeGreaterThan(0);
    for (const url of state.openRequests) {
      expect(url).toContain("open=true");
      expect(url).toContain("account_id=101");
    }

    // 成交动态已迁入独立「成交」Tab；挂单 Tab 不再混排成交/撤单。
    await expect(page.locator(".feed-row")).toHaveCount(0);
  });
});

test.describe("S-01 撤单", () => {
  test("二次确认 → 轮询至 CANCELLED；超时只提示刷新且不重发", async ({ page }) => {
    test.setTimeout(90_000);
    const state = await openDashboardWithMock(page);

    // 二次确认：取消不发请求
    await page.getByTestId("order-cancel-ORD-rb2701").click();
    await expect(page.locator(".n-dialog")).toContainText("确认撤单");
    await expect(page.locator(".n-dialog")).toContainText("撤单后不可恢复");
    await page.getByRole("button", { name: "取消" }).click();
    expect(state.cancelCalls).toEqual([]);

    // 确认后轮询到 CANCELLED
    await page.getByTestId("order-cancel-ORD-rb2701").click();
    await page.getByRole("button", { name: "确认撤单" }).click();
    await expect(page.getByText(/撤单已提交/)).toBeVisible();
    await expect(page.getByText(/已撤单：rb2701/)).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId("order-cancel-ORD-rb2701")).toHaveCount(0);
    expect(state.cancelCalls).toEqual(["ORD-rb2701"]);

    // 柜台回报不到：10s 后只提示刷新，撤单不得重发
    state.stallCancel = true;
    await page.getByTestId("order-cancel-ORD-cu2701").click();
    await page.getByRole("button", { name: "确认撤单" }).click();
    await expect(page.getByText("撤单状态未确认，请刷新订单列表查看")).toBeVisible({
      timeout: 30_000,
    });
    expect(state.cancelCalls).toEqual(["ORD-rb2701", "ORD-cu2701"]);
    // 超时后订单仍在列表（只提示，不臆测终态）
    await expect(page.getByTestId("order-cancel-ORD-cu2701")).toBeVisible();
  });

  test("撤单失败给友好提示，不展示 API 原文", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    state.cancelStatus = 409;
    state.cancelDetail = "订单已撤销（重复撤单无需处理）";

    await page.getByTestId("order-cancel-ORD-rb2701").click();
    await page.getByRole("button", { name: "确认撤单" }).click();
    await expect(page.getByText(/订单已撤销/)).toBeVisible({ timeout: 5000 });
    await expect(page.getByText(/无需重复操作/)).toBeVisible();
    await expect(page.getByText(/API \/api\/trading\/orders/)).toHaveCount(0);
  });
});

test.describe("S-01 改价/改量", () => {
  test("二次确认后调用 C05 且只发送变化字段；成功后刷新列表", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    const openRequestsBefore = state.openRequests.length;

    await page.getByTestId("order-amend-ORD-rb2701").click();
    const price = page.getByTestId("amend-price").locator("input");
    const qty = page.getByTestId("amend-quantity").locator("input");
    await expect(price).toHaveValue("3000");
    await expect(qty).toHaveValue("2");

    await price.fill("3010");
    await price.blur();
    await qty.fill("4");
    await qty.blur();
    await page.getByTestId("amend-submit").click();

    const confirm = page.locator(".n-dialog");
    await expect(confirm).toContainText("确认改价/改量");
    // 确认文案必须带合约/方向/动作/数量/价格，避免只靠弹窗背景记单
    await expect(confirm).toContainText("rb2701");
    await expect(confirm).toContainText("多");
    await expect(confirm).toContainText("开仓");
    await expect(confirm).toContainText("总量 4 手");
    await expect(confirm).toContainText("3,010.00");
    await page.getByRole("button", { name: "确认改单" }).click();

    await expect(page.getByText(/改单已投递/)).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText(/新单尚未确认/)).toBeVisible();
    expect(state.amendCalls).toEqual([
      { orderId: "ORD-rb2701", body: { limit_price: "3010", quantity: 4, reason: "user_amend" } },
    ]);
    // 成功后必须刷新挂单：旧单移出活动列表，新单按目标总量/新价显示
    await expect(page.getByTestId("order-cancel-ORD-rb2701")).toHaveCount(0);
    await expect(page.getByTestId("order-amend-ORD-AMEND-rb2701")).toBeVisible();
    await expect(page.getByTestId("open-orders-tab")).toContainText("3,010.00");
    expect(state.openRequests.length).toBeGreaterThan(openRequestsBefore);
    // 成功后弹窗关闭
    await expect(page.getByText("确认改价/改量")).toHaveCount(0);
  });

  test("504：提示原挂单状态未确认，不自动重下", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    state.amendStatus = 504;

    await page.getByTestId("order-amend-ORD-rb2701").click();
    const price = page.getByTestId("amend-price").locator("input");
    await price.fill("3020");
    await price.blur();
    await page.getByTestId("amend-submit").click();
    await page.getByRole("button", { name: "确认改单" }).click();

    await expect(page.getByTestId("amend-error")).toContainText("撤单未确认，本次未重新下单");
    await expect(page.getByTestId("amend-error")).toContainText("不会自动重下");
    await expect(page.getByTestId("amend-error")).toContainText("刷新挂单");
    await expect(page.getByText(/API \/api\/trading\/orders/)).toHaveCount(0);
    expect(state.amendCalls).toHaveLength(1);
  });

  test("502：提示原单已撤、请手动重新下单", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    state.amendStatus = 502;

    await page.getByTestId("order-amend-ORD-rb2701").click();
    const price = page.getByTestId("amend-price").locator("input");
    await price.fill("3030");
    await price.blur();
    await page.getByTestId("amend-submit").click();
    await page.getByRole("button", { name: "确认改单" }).click();

    await expect(page.getByTestId("amend-error")).toContainText(
      "原挂单已撤销，但重新下单失败",
    );
    await expect(page.getByTestId("amend-error")).toContainText("手动重新下单");
    await expect(page.getByText(/API \/api\/trading\/orders/)).toHaveCount(0);
    expect(state.amendCalls).toHaveLength(1);
  });

  test("409 ORDER_NOT_AMENDABLE：提示只能撤单后手动重下", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    state.amendStatus = 409;
    state.amendCode = "ORDER_NOT_AMENDABLE";

    await page.getByTestId("order-amend-ORD-rb2701").click();
    const price = page.getByTestId("amend-price").locator("input");
    await price.fill("3040");
    await price.blur();
    await page.getByTestId("amend-submit").click();
    await page.getByRole("button", { name: "确认改单" }).click();

    await expect(page.getByTestId("amend-error")).toContainText("该挂单当前不可改价/改量");
    await expect(page.getByTestId("amend-error")).toContainText("撤单后手动重下");
    expect(state.amendCalls).toHaveLength(1);
  });

  test("422 AMEND_QUANTITY_BELOW_FILLED：目标总量必须大于已成交量", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    state.amendStatus = 422;
    state.amendCode = "AMEND_QUANTITY_BELOW_FILLED";

    await page.getByTestId("order-amend-ORD-rb2701").click();
    const price = page.getByTestId("amend-price").locator("input");
    await price.fill("3050");
    await price.blur();
    await page.getByTestId("amend-submit").click();
    await page.getByRole("button", { name: "确认改单" }).click();

    await expect(page.getByTestId("amend-error")).toContainText("目标总量必须大于已成交量");
    await expect(page.getByTestId("amend-error")).toContainText("先撤单");
    expect(state.amendCalls).toHaveLength(1);
  });
});

test.describe("S-01 账号切换与空态", () => {
  test("切换账号后当前挂单跟随新账号", async ({ page }) => {
    const state = await openDashboardWithMock(page);
    await expect(page.getByTestId("open-orders-tab")).toContainText("rb2701");

    await switchViaTopBar(page, B.name);
    await expect(page.getByTestId("open-orders-tab")).toContainText("zn2701", {
      timeout: 10_000,
    });
    await expect(page.getByTestId("open-orders-tab")).not.toContainText("rb2701");
    // 切到 B 后挂单请求必须使用 B 的 account_id（不得沿用 A 的上下文）
    expect(state.openRequests.some((url) => url.includes("account_id=102"))).toBe(true);
    // B 单是卖出平仓：方向/开平同步展示
    await expect(page.getByTestId("open-orders-tab")).toContainText("空");
    await expect(page.getByTestId("open-orders-tab")).toContainText("平仓");
  });

  test("无激活账号：挂单卡空态，不发挂单请求", async ({ page }) => {
    await login(page);
    await page.waitForTimeout(1000);
    const noActive = defaultMockState([{ ...A, is_active: false }, B]);
    const mock = await installMock(page, noActive);
    const state = await installOrdersMock(page);
    mock.tradeRequests.length = 0;

    await page.goto("/dashboard");
    await openTradingDeskTab(page, "open-orders");
    await expect(page.getByTestId("no-active-account").first()).toBeVisible();
    await expect(page.getByTestId("open-orders-empty")).toContainText("未激活交易账号");
    expect(state.openRequests).toEqual([]);
  });
});
