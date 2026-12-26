/** E2E：账号上下文、切换竞态、三态、来源/新鲜度、可平量。
 *
 *  交易/行情接口全部 mock，不依赖 SimNow 真实凭证；账号跟随用例见
 *  follow_active_account.spec.ts（使用 E2E seed 账号）。
 */
import { expect, test } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount, switchViaTopBar, tradeRequestPaths, openTradingDeskTab } from "./e2e_helpers";

const A = mockAccount(101, "E2E-MOCK-A", true);
const B = mockAccount(102, "E2E-MOCK-B", false);

function noActiveState() {
  return defaultMockState([{ ...A, is_active: false }, B]);
}

test.describe("账户上下文强制化", () => {
  test("无激活账号：空态 + 交易类请求 0 条 + 下单/创建/导入禁用", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    // 等登录后的真实 dashboard 请求收尾，再安装 mock 并整页重载，
    // 避免旧页面的在途请求污染“无 activeId 不发交易请求”的断言。
    await page.waitForTimeout(1000);
    const mock = await installMock(page, noActiveState());
    mock.tradeRequests.length = 0;

    await page.goto("/dashboard");
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.locator(".metric-value").first()).toHaveText("--");
    await expect(page.locator(".metric-value").nth(1)).toHaveText("--");

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("protective-create")).toBeDisabled();

    await page.goto("/settlements");
    // 默认 Tab 是“权益”；结算记录空态在“结算记录”Tab 内，先切换再断言（不改业务默认）。
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    await expect(page.getByTestId("no-active-account")).toBeVisible();
    await expect(page.getByTestId("settlements-import")).toBeDisabled();

    await page.goto("/market/rb");
    await expect(page.getByTestId("order-no-account")).toBeVisible();
    await expect(page.getByRole("button", { name: "买开" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "卖开" })).toBeDisabled();
    await expect(page.getByTestId("order-close")).toBeDisabled();

    // 无 activeId 时不得发出任何交易类请求（更不得走“本人全部账号”缺省）。
    expect(tradeRequestPaths(mock)).toEqual([]);
    expect(pageErrors).toEqual([]);
  });

  test("有激活账号：所有交易请求都带 account_id=A", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await page.waitForTimeout(1000);
    const mock = await installMock(page, defaultMockState([A, B]));
    mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "1" }];
    mock.tradeRequests.length = 0;

    await page.goto("/dashboard");
    await expect(page.getByText("rb2701")).toBeVisible();
    await expect(page.locator(".metric-value").first()).toHaveText("111,111.00");

    await openTradingDeskTab(page, "protective");
    await expect(page.getByTestId("protective-create")).toBeEnabled();

    await page.goto("/settlements");
    await expect(page.getByTestId("settlements-import")).toBeEnabled();

    await page.goto("/market/rb");
    await expect(page.getByTestId("order-position-source")).toContainText("CTP 柜台");

    const requests = tradeRequestPaths(mock);
    expect(requests.length).toBeGreaterThan(0);
    for (const url of requests) {
      expect(new URL(url).searchParams.get("account_id"), url).toBe("101");
    }
    expect(pageErrors).toEqual([]);
  });
});

test.describe("切换账号清空与竞态", () => {
  test("切换瞬间清空、旧响应不覆盖新账号、连续切换不串数据、退出重置", async ({ page }) => {
    test.setTimeout(90_000);
    await login(page);
    const mock = await installMock(page, defaultMockState([A, B]));

    await page.goto("/dashboard");
    await expect(page.getByText("A2701")).toBeVisible();
    await expect(page.locator(".metric-value").first()).toHaveText("111,111.00");

    // 让 A 的持仓请求延迟 2s，再切到 B；A 的旧响应返回后必须被丢弃。
    mock.state.delayPositionsFor = 101;
    mock.state.delayMs = 2000;
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await switchViaTopBar(page, B.name);

    await expect(page.getByText("B2701")).toBeVisible();
    await expect(page.locator(".metric-value").first()).toHaveText("222,222.00");
    await expect(page.getByText("A2701")).toHaveCount(0);
    await page.waitForTimeout(2500);
    await expect(page.getByText("B2701")).toBeVisible();
    await expect(page.getByText("A2701")).toHaveCount(0);

    mock.state.delayPositionsFor = null;
    mock.state.delayMs = 0;

    // 连续切换 5 次：每次切换只应产生一组持仓请求，且不残留旧账号数据。
    const sequence = [
      { account: A, contract: "A2701" },
      { account: B, contract: "B2701" },
      { account: A, contract: "A2701" },
      { account: B, contract: "B2701" },
      { account: A, contract: "A2701" },
    ];
    for (const step of sequence) {
      const before = mock.positionsCallsFor(step.account.id).length;
      await switchViaTopBar(page, step.account.name);
      await expect(page.getByText(step.contract)).toBeVisible();
      const after = mock.positionsCallsFor(step.account.id).length;
      // R-26：account store（摘要/SSE 载体）+ 工作台持仓 Tab 分页各发一次，
      // 允许事件刷新兜底，但不应出现“每切一次账号累积多组旧账号请求”。
      expect(after - before, `切换 ${step.account.name} 的持仓请求组数`).toBeLessThanOrEqual(3);
    }
    await expect(page.getByText("A2701")).toBeVisible();
    await expect(page.getByText("B2701")).toHaveCount(0);

    // 退出登录重置交易 store：重新登录后不得出现上个账号数据。
    await page.getByRole("button", { name: "退出" }).click();
    await expect(page).toHaveURL(/\/login/);
    await login(page);
    await expect(page.getByText("A2701")).toBeVisible();
    await expect(page.getByText("B2701")).toHaveCount(0);
  });
});

test.describe("失败三态", () => {
  test("error 可见 + 重试恢复；empty 与 error 可区分；失败不静默保留旧数据", async ({ page }) => {
    await login(page);
    const mock = await installMock(page, defaultMockState([A, B]));

    await page.goto("/dashboard");
    await expect(page.locator(".metric-value").first()).toHaveText("111,111.00");

    // summary 500：错误 3s 内可见，旧数据带“可能过期”标识。
    mock.state.summaryStatus = 500;
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByTestId("account-error")).toBeVisible({ timeout: 3000 });
    // S-12：错误只展示中文文案与下一步，API 路径/原文不得上屏。
    await expect(page.getByTestId("account-error")).toContainText("服务暂时不可用");
    await expect(page.getByTestId("account-error")).not.toContainText("API /");
    await expect(page.getByTestId("summary-source")).toContainText("刷新失败");

    mock.state.summaryStatus = null;
    await page.getByTestId("account-retry").click();
    await expect(page.getByTestId("account-error")).toBeHidden();
    await expect(page.locator(".metric-value").first()).toHaveText("111,111.00");

    // 空持仓：empty 文案可见且没有 error。
    mock.state.positionsByAccount[101] = [];
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByTestId("positions-empty")).toContainText("暂无持仓");
    await expect(page.getByTestId("account-error")).toBeHidden();

    // positions 500：error 态与 empty 态文案不同。
    mock.state.positionsStatus = 500;
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByTestId("account-error")).toBeVisible({ timeout: 3000 });
    await expect(page.getByTestId("positions-error-empty")).toContainText("持仓数据加载失败");
    await expect(page.getByTestId("positions-empty")).toHaveCount(0);

    mock.state.positionsStatus = null;
    await page.getByTestId("account-retry").click();
    await expect(page.getByTestId("account-error")).toBeHidden();
    // 工作台各 Tab 独立重试：摘要恢复后，持仓列表用自己的重试按钮重新加载。
    await page.getByTestId("positions-retry").click();
    await expect(page.getByTestId("positions-empty")).toContainText("暂无持仓");
  });
});

test.describe("来源与新鲜度", () => {
  test("BROKER 新鲜 → 180s 陈旧提示 → LOCAL 不得标成 BROKER", async ({ page }) => {
    await login(page);
    const mock = await installMock(page, defaultMockState([A, B]));

    await page.goto("/dashboard");
    await expect(page.getByTestId("position-source")).toContainText("CTP 柜台快照");
    await expect(page.getByTestId("position-source")).not.toContainText("可能已过期");
    await expect(page.getByTestId("summary-source")).toContainText("柜台资金快照");
    await expect(page.getByTestId("summary-source")).not.toContainText("可能已过期");

    mock.state.checkedAt = new Date(Date.now() - 181_000).toISOString();
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByTestId("position-source")).toContainText("可能已过期");
    await expect(page.getByTestId("summary-source")).toContainText("可能已过期");

    mock.state.source = "LOCAL";
    mock.state.checkedAt = null;
    await page.getByRole("button", { name: "刷新", exact: true }).click();
    await expect(page.getByTestId("position-source")).toContainText("本地投影");
    await expect(page.getByTestId("position-source")).not.toContainText("CTP 柜台快照");
    // 资金只有柜台 Balance / 结算单才可用；LOCAL 日切仅策略切片，不能冒充账户总权益。
    await expect(page.getByTestId("summary-source")).toContainText("资金不可用");
    await expect(page.getByTestId("summary-source")).toContainText("非柜台权威");
    await expect(page.getByTestId("summary-source")).not.toContainText("柜台资金快照");
    await expect(page.getByTestId("funds-unavailable")).toContainText("柜台资金不可用");
    await expect(page.getByTestId("summary-equity")).toHaveText("--");
  });
});

test.describe("可平量以后端为准", () => {
  test("柜台有仓时按钮可用；平多 direction=SHORT；失败只 toast 剩余手数", async ({ page }) => {
    await login(page);
    const mock = await installMock(page, defaultMockState([A, B]));
    mock.state.source = "BROKER";
    mock.state.positionsByAccount[101] = [{ contract: "rb2701", direction: "LONG", quantity: "1" }];

    await page.goto("/market/rb");
    await expect(page.getByTestId("order-position-source")).toContainText("CTP 柜台");
    // F-10：面板不再展示可平量数字
    await expect(page.getByText("可平量")).toHaveCount(0);

    const closeButton = page.getByTestId("order-close");
    await expect(closeButton).toBeEnabled();
    mock.state.closeTaskPostStatus = 400;
    mock.state.closeTaskPostDetail = {
      detail: {
        code: "CLOSE_INSUFFICIENT",
        message: "可平量不足：rb2701 LONG 柜台可平 0 手",
        context: { contract: "rb2701", remaining: "0" },
      },
    };
    await closeButton.click();
    await expect(page.getByText("平多确认")).toBeVisible();
    await page.getByRole("button", { name: "确认平仓" }).click();

    // F-10：失败只 toast（品种 + 剩余手数），弹窗已关闭，API 原文不上屏
    await expect(page.getByText("rb2701 平仓失败，剩余 0 手")).toBeVisible({ timeout: 5000 });
    await expect(page.getByTestId("order-confirm-modal")).toBeHidden({ timeout: 1000 });
    await expect(page.getByText(/API \/api\/trading/)).toHaveCount(0);
    expect(mock.state.lastCloseTaskBody).toMatchObject({
      contract: "rb2701",
      direction: "SHORT",
      offset: "CLOSE",
      quantity: 1,
    });
  });
});

test.describe("换月联动标记（总览持仓）", () => {
  test("旧合约持仓命中 active plan → 待移仓，可跳转换月详情", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await page.waitForTimeout(1000);
    const mock = await installMock(page, defaultMockState([A, B]));
    mock.state.positionsByAccount[101] = [{ contract: "A2701", direction: "LONG", quantity: "1" }];
    const plan = {
      plan_id: "roll-home-1",
      owner_id: 1,
      account_id: 101,
      symbol: "A",
      old_contract: "A2701",
      new_contract: "A2705",
      direction: "LONG",
      trigger_source: "validated_event",
      status: "WAITING_EXEC_BAR",
      ownership_kind: "STRATEGY",
      planned_qty: "1",
      strategy_qty: "1",
      manual_qty: "0",
      external_qty: "0",
      cost_unknown_qty: "0",
      reduced_qty: "0",
      close_filled: "0",
      open_filled: "0",
      cost_basis_source: "OWNERSHIP",
      cost_basis_price: "3000",
      event_ts: "2026-01-15T16:30:00",
      decision_ts: "2026-01-15T16:30:00",
      target_exec_bar_ts: "2026-01-16T09:00:00",
      detected_at: "2026-01-15T16:30:05",
      started_at: null,
      finished_at: null,
      attempts: 0,
      last_error: null,
    };
    await page.route("**/api/rolls**", async (route) => {
      if (route.request().method() !== "GET") return route.continue();
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/rolls") return route.fulfill({ json: { rolls: [plan] } });
      if (path === "/api/rolls/roll-home-1") {
        return route.fulfill({ json: { ...plan, legs: [], events: [], risks: [] } });
      }
      return route.continue();
    });

    await page.goto("/dashboard");
    const mark = page.getByTestId("position-roll-mark");
    await expect(mark).toHaveText("待移仓");
    // 点击标记只跳换月详情，不触发持仓行的品种详情点击。
    await mark.click();
    await expect(page).toHaveURL(/\/rolls\?plan_id=roll-home-1/);
    await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
