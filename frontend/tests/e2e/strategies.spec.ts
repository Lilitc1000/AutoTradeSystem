/** 策略库（B-016）：实例不再选择/展示 SIM/LIVE 模式；启动绑定激活账号；
 *  实例显示“绑定账号 + 环境”或“未绑定”；历史 mode 忽略；日志 PENDING 中文化。
 *
 *  策略/实例/账号数据用 page.route mock，避免依赖真实策略库/账号权限；
 *  登录仍走 E2E 播种账号。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const BRIEF = {
  id: 1,
  strategy_id: "trend",
  name: "趋势策略",
  type: "PYTHON",
  universe: ["rb"],
  status: "ACTIVE",
  kind: "CODE",
  runnable: true,
  created_at: "2026-11-01T09:00:00",
};

const DETAIL = {
  ...BRIEF,
  code: "# demo strategy",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "# demo strategy",
      code_hash: "abcdef1234567890",
      params_schema: {},
      changelog: "初始版本",
      created_at: "2026-11-01T09:00:00",
    },
  ],
};

function instance(overrides: Record<string, unknown>) {
  return {
    strategy_pk: 1,
    strategy_version_pk: 1,
    param_version: 1,
    subscriptions: [{ symbol: "rb", interval: "15m" }],
    capital_slice: "1000000",
    slice_peak: "0",
    daily_pnl: "0",
    state: {},
    last_bar_ts: null,
    last_heartbeat_at: null,
    last_error: null,
    created_at: "2026-11-01T09:00:00",
    updated_at: "2026-11-01T09:00:00",
    ...overrides,
  };
}

const INSTANCES = {
  instances: [
    // 历史实例：mode=SHADOW 只作 legacy 占位，前端必须忽略并显示“未绑定”。
    instance({ instance_id: "legacy-shadow-1", mode: "SHADOW", status: "STOPPED" }),
    // 已启动实例：绑定账号 318，环境快照 SIM。
    instance({
      instance_id: "bound-1",
      mode: "SIM",
      account_id: 318,
      execution_environment: "SIM",
      bound_at: "2026-11-08T10:00:00",
      status: "RUNNING",
    }),
  ],
};

const ACCOUNT = {
  id: 318,
  name: "SimNow 主账号",
  broker_id: "9999",
  environment: "SIM",
  effective_environment: "SIM",
  environment_warning: null,
  user_id: "e2e318",
  app_id: "simnow_client_test",
  md_front: "tcp://md",
  trade_front: "tcp://trade",
  is_active: true,
  has_auth_code: true,
  last_test_ok: null,
  last_test_at: null,
  last_test_msg: null,
  created_at: "2026-11-01T09:00:00",
};

async function openInstancesTab(page: Page) {
  await page.goto("/strategies");
  await page.locator(".strategy-item").first().click();
  await page.locator(".n-tabs-tab").filter({ hasText: "实例监控" }).click();
}

test.describe("策略库：实例绑定账号（B-016）", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
    await page.route(/\/api\/strategies$/, (route) =>
      route.fulfill({ json: { strategies: [BRIEF] } }),
    );
    await page.route(/\/api\/strategies\/trend$/, (route) =>
      route.fulfill({ json: DETAIL }),
    );
    await page.route(/\/api\/strategies\/instances$/, (route) =>
      route.fulfill({ json: INSTANCES }),
    );
    // B8-D：实例监控 tab 会轮询 state/events；这里返回空态，避免落到真实实例。
    await page.route(/\/api\/strategies\/trend\/instances\/[^/]+\/state/, (route) =>
      route.fulfill({
        json: {
          instance_id: "bound-1",
          strategy_id: "trend",
          schema_version: 1,
          status: "RUNNING",
          runtime_kind: "IR",
          plan_source: "form_generated",
          last_event_seq: 0,
          heartbeat_at: null,
          updated_at: null,
          source: "db",
          symbols: {},
        },
      }),
    );
    await page.route(/\/api\/strategies\/instances\/[^/]+\/events/, (route) =>
      route.fulfill({ json: { items: [], has_more: false, next_seq: 0 } }),
    );
    await page.route(/\/api\/accounts$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { accounts: [ACCOUNT] } });
      }
      return route.continue();
    });
  });

  test("新建实例不再提供运行模式，提交请求不带 mode", async ({ page }) => {
    let createBody: Record<string, unknown> | null = null;
    await page.route(/\/api\/strategies\/trend\/instances$/, async (route) => {
      if (route.request().method() === "POST") {
        createBody = route.request().postDataJSON() as Record<string, unknown>;
        return route.fulfill({ json: instance({ instance_id: "new-1", mode: "SIM", status: "STOPPED" }) });
      }
      return route.continue();
    });

    await page.goto("/strategies");
    await page.locator(".strategy-item").first().click();
    await page.getByRole("button", { name: "新建实例" }).click();

    const modal = page.locator(".n-modal").filter({ hasText: "新建运行实例" });
    await expect(modal).toBeVisible();
    await expect(modal.getByText("运行模式")).toHaveCount(0);
    await expect(modal.getByTestId("instance-binding-hint")).toContainText(
      "启动时自动绑定当前激活交易账号",
    );
    await expect(page.getByText(/SHADOW|影子/)).toHaveCount(0);

    await modal.getByRole("button", { name: "创建实例" }).click();
    await expect.poll(() => createBody).not.toBeNull();
    expect(createBody).not.toHaveProperty("mode");
    expect(createBody).toMatchObject({
      version: 1,
      subscriptions: [{ symbol: "rb", interval: "15m" }],
    });
  });

  test("实例展示绑定账号/环境或未绑定；历史 SHADOW 模式被忽略且可启动", async ({ page }) => {
    await openInstancesTab(page);

    const legacy = page.locator(".instance-row").filter({ hasText: "legacy-shadow-1" });
    await expect(legacy).toBeVisible();
    await expect(legacy.getByTestId("instance-binding")).toContainText("未绑定");
    await expect(legacy.getByText("待迁移", { exact: true })).toHaveCount(0);
    await expect(legacy.getByRole("button", { name: "启动" })).toBeEnabled();

    const bound = page.locator(".instance-row").filter({ hasText: "bound-1" });
    await expect(bound.getByTestId("instance-binding")).toContainText("绑定 SimNow 主账号");
    await expect(bound.getByTestId("instance-env-tag")).toContainText("仿真");
  });

  test("日志里的 PENDING 显示为待执行信号", async ({ page }) => {
    await page.route(/\/api\/strategies\/instances\/bound-1\/logs/, (route) =>
      route.fulfill({
        json: {
          logs: [{ ts: "2026-11-08T10:00:00", level: "INFO", message: "PENDING 信号已取消" }],
        },
      }),
    );
    await openInstancesTab(page);

    const bound = page.locator(".instance-row").filter({ hasText: "bound-1" });
    await bound.getByRole("button", { name: "日志" }).click();
    const modal = page.locator(".n-modal").filter({ hasText: "运行日志" });
    await expect(modal.getByText("待执行信号 信号已取消")).toBeVisible();
    await expect(modal.getByText(/PENDING/)).toHaveCount(0);
  });

  test("换月联动：实例显示 ROLLING 与最近移仓计划", async ({ page }) => {
    const meResp = await page.request.get("/api/auth/me");
    const myId = meResp.ok() ? (((await meResp.json()) as { id?: number | null }).id ?? null) : null;
    await page.route(/\/api\/accounts$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { accounts: [{ ...ACCOUNT, owner_id: myId }] } });
      }
      return route.continue();
    });
    const plan = {
      plan_id: "roll-strategy-1",
      owner_id: myId,
      account_id: 318,
      symbol: "rb",
      old_contract: "rb2701",
      new_contract: "rb2705",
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
      if (path === "/api/rolls/roll-strategy-1") {
        return route.fulfill({ json: { ...plan, legs: [], events: [], risks: [] } });
      }
      return route.continue();
    });

    await openInstancesTab(page);
    const bound = page.locator(".instance-row").filter({ hasText: "bound-1" });
    await expect(bound.getByTestId("instance-rolling-tag")).toHaveText("ROLLING");
    await expect(bound.getByTestId("instance-roll-link")).toHaveText("最近移仓计划");

    await bound.getByTestId("instance-roll-link").click();
    await expect(page).toHaveURL(/\/rolls\?plan_id=roll-strategy-1/);
    await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
  });

  test("启动被拒时展示“请先创建并激活交易账号”", async ({ page }) => {
    // 覆盖无激活账号的拒绝路径（普通用户本地提示 / 管理员后端 422 文案一致）。
    await page.route(/\/api\/accounts$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { accounts: [] } });
      }
      return route.continue();
    });
    await page.route(/\/api\/strategies\/instances\/legacy-shadow-1\/start/, (route) =>
      route.fulfill({ status: 422, json: { detail: "请先创建并激活交易账号" } }),
    );

    await openInstancesTab(page);
    const legacy = page.locator(".instance-row").filter({ hasText: "legacy-shadow-1" });
    await legacy.getByRole("button", { name: "启动" }).click();
    await expect(page.getByText("请先创建并激活交易账号").first()).toBeVisible();
  });
});
