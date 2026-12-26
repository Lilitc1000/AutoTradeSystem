/** E2E：换月计划页（设计 §14.4）。
 *
 *  隔离 lane（`scripts/test/run_e2e.sh`）不启动 trade_gateway，数据库里也没有可移仓持仓，
 *  因此计划列表/详情/预检用 `page.route` mock（与既有 E2E fixture 模式一致，不碰生产）；
 *  账号上下文用隔离用户自己的 E2E 账号 mock（owner_id 取真实 /me.id）。
 *
 *  覆盖：页面可打开 + 空态、列表 + 状态筛选、详情抽屉（腿/成本“不适用”/风险/操作入口）、
 *  409 预检阻断中文原因（不得直出原始 JSON）、真实创建二次确认、无控制台错误。
 */
import { expect, test, type Page, type Route } from "@playwright/test";
import type { RollPlanView, RollPreviewView, RollLegView } from "../../src/api/rolls";
import { login } from "./e2e_helpers";

const ACCOUNT_ID = 9001;
const ACCOUNT_NAME = "E2E-RC-H";

function json(route: Route, body: unknown, status = 200): Promise<void> {
  return route.fulfill({ status, json: body });
}

/** 用隔离用户自己的账号替换 /api/accounts（owner_id 必须等于 /me.id 才是交易上下文）。 */
async function installAccountMock(page: Page): Promise<void> {
  const resp = await page.request.get("/api/auth/me");
  const myId = resp.ok() ? (((await resp.json()) as { id?: number | null }).id ?? null) : null;
  await page.route("**/api/accounts*", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname !== "/api/accounts" || route.request().method() !== "GET") {
      return route.continue();
    }
    return json(route, {
      accounts: [
        {
          id: ACCOUNT_ID,
          owner_id: myId,
          name: ACCOUNT_NAME,
          broker_id: "9999",
          user_id: "e2e-rc-h",
          md_front: "tcp://127.0.0.1:1",
          trade_front: "tcp://127.0.0.1:1",
          is_active: true,
        },
      ],
    });
  });
}

function mockLeg(overrides: Partial<RollLegView> = {}): RollLegView {
  return {
    leg_group: "STRATEGY",
    leg_type: "CLOSE_OLD",
    seq: 1,
    contract: "rb2701",
    direction: "LONG",
    quantity: "2",
    filled_qty: "0",
    status: "PENDING",
    protective_id: null,
    cost_basis_source: "NOT_APPLICABLE",
    cost_basis_price: "NOT_APPLICABLE",
    error: null,
    ...overrides,
  };
}

function mockPlan(overrides: Partial<RollPlanView> = {}): RollPlanView {
  return {
    plan_id: "roll-e2e-1",
    owner_id: 1,
    account_id: ACCOUNT_ID,
    symbol: "rb",
    old_contract: "rb2701",
    new_contract: "rb2705",
    direction: "LONG",
    trigger_source: "validated_event",
    status: "WAITING_EXEC_BAR",
    ownership_kind: "STRATEGY",
    planned_qty: "2",
    strategy_qty: "2",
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
    ...overrides,
  };
}

const PREVIEW: RollPreviewView = {
  dry_run: true,
  account_id: ACCOUNT_ID,
  symbol: "rb",
  old_contract: "rb2701",
  new_contract: "rb2705",
  direction: "LONG",
  status: "WAITING_EXEC_BAR",
  manual_required: false,
  reasons: [],
  planned_qty: "2",
  strategy_qty: "2",
  manual_qty: "0",
  external_qty: "0",
  cost_unknown_qty: "0",
  reduced_qty: "0",
  cost_basis_source: "OWNERSHIP",
  cost_basis_price: "3000",
  executable: true,
  deferred: false,
  legs: [
    mockLeg({ leg_type: "CLOSE_OLD" }),
    mockLeg({
      leg_type: "OPEN_NEW",
      seq: 2,
      contract: "rb2705",
      cost_basis_source: "NOT_APPLICABLE",
      cost_basis_price: "NOT_APPLICABLE",
    }),
  ],
};

interface RollsMockState {
  plans: RollPlanView[];
  /** 预检 POST 返回 409 ROLL_PRECHECK_BLOCKED。 */
  previewBlocked: boolean;
  /** 列表 GET 返回 500（验证错误态不冒充空态）。 */
  listError: boolean;
  actions: string[];
  creates: Record<string, unknown>[];
}

/** mock /api/rolls*：列表/详情/预检/动作；其余请求走真实后端。 */
async function installRollsMock(page: Page, state: RollsMockState): Promise<RollsMockState> {
  await page.route("**/api/rolls**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;

    if (path === "/api/rolls" && req.method() === "GET") {
      if (state.listError) return json(route, { detail: "mock rolls list failure" }, 500);
      const status = url.searchParams.get("status");
      return json(route, {
        rolls: state.plans.filter((plan) => !status || plan.status === status),
        account_id: ACCOUNT_ID,
      });
    }

    if (path === "/api/rolls" && req.method() === "POST") {
      state.creates.push((req.postDataJSON() as Record<string, unknown>) ?? {});
      if (state.previewBlocked) {
        return json(
          route,
          {
            detail: {
              code: "ROLL_PRECHECK_BLOCKED",
              message: "换月预检未通过：旧合约无持仓",
              context: { reasons: ["OLD_CONTRACT_NO_POSITION"] },
            },
          },
          409,
        );
      }
      return json(route, PREVIEW);
    }

    const detail = /^\/api\/rolls\/([^/]+)$/.exec(path);
    if (detail && req.method() === "GET") {
      const plan = state.plans.find((item) => item.plan_id === detail[1]);
      if (!plan) {
        return json(route, { detail: { code: "ROLL_NOT_FOUND", message: "换月计划不存在", context: {} } }, 404);
      }
      return json(route, {
        ...plan,
        legs: [
          mockLeg({
            status: "FILLED",
            filled_qty: "2",
            cost_basis_source: "OWNERSHIP",
            cost_basis_price: "3000",
          }),
          mockLeg({ leg_type: "OPEN_NEW", seq: 2, contract: "rb2705", filled_qty: "0" }),
          mockLeg({
            leg_type: "PROTECTIVE_REBUILD",
            seq: 3,
            contract: "rb2705",
            quantity: "2",
            protective_id: "po-roll-e2e-1",
          }),
        ],
        events: [
          {
            action: "roll.detected",
            actor: "system",
            detail: { plan_id: plan.plan_id, reason: "validated_event" },
            created_at: "2026-01-15T16:30:05",
          },
          {
            action: "roll.deferred",
            actor: "system",
            detail: { reason: "EXEC_BAR_NOT_REACHED" },
            created_at: "2026-01-15T16:30:06",
          },
        ],
        risks:
          plan.status === "MANUAL_REQUIRED"
            ? [
                {
                  rule: "ROLL_MANUAL_REQUIRED",
                  severity: "HIGH",
                  detail: { reason: "PROTECTIVE_PRICE_INVALID" },
                  created_at: "2026-01-16T09:00:02",
                },
                {
                  rule: "ROLL_REDUCED_BY_POSITION_LIMIT",
                  severity: "MEDIUM",
                  detail: { reason: "ROLL_REDUCED_BY_POSITION_LIMIT" },
                  created_at: "2026-01-16T09:00:03",
                },
              ]
            : [],
      });
    }

    const action = /^\/api\/rolls\/([^/]+)\/(retry|manual-resolve|cancel)$/.exec(path);
    if (action && req.method() === "POST") {
      state.actions.push(action[2]);
      const plan = state.plans.find((item) => item.plan_id === action[1]);
      if (plan) {
        plan.status = action[2] === "cancel" ? "CANCELLED" : action[2] === "retry" ? "CLOSE_SUBMITTED" : "MANUAL_REQUIRED";
      }
      return json(route, { plan_id: action[1], status: plan?.status ?? "MANUAL_REQUIRED" });
    }

    return route.continue();
  });
  return state;
}

function baseState(plans: RollPlanView[], previewBlocked = false, listError = false): RollsMockState {
  return { plans, previewBlocked, listError, actions: [], creates: [] };
}

/** 收集页面 error 级 console 与未捕获异常（用例结束时断言为空）。 */
function collectPageErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    // 浏览器对预期 HTTP 响应（登录前 401 探活、预检 mock 409）会打资源加载日志；
    // 这不是应用异常，真正的前端错误用 pageerror/console.error 捕获。
    if (msg.text().includes("Failed to load resource")) return;
    errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

test.describe("换月计划页", () => {
  test("页面可打开、空态与导航入口", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    await installRollsMock(page, baseState([]));
    await page.goto("/rolls");

    await expect(page.locator("h1.page-title")).toHaveText("换月");
    await expect(page.getByText("先平旧后开新 · 目标执行周期")).toBeVisible();
    await expect(page.getByTestId("rolls-empty")).toBeVisible();
    await expect(page.getByText("暂无换月计划")).toBeVisible();
    // 空态入口与页头按钮同一措辞。
    await expect(page.getByTestId("rolls-empty-create")).toHaveText("预检 / 创建计划");
    await expect(page.getByRole("link", { name: "换月" })).toBeVisible();
    expect(errors).toEqual([]);
  });

  test("列表展示、状态筛选与刷新", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    const state = await installRollsMock(
      page,
      baseState([
        mockPlan({
          plan_id: "roll-e2e-manual",
          status: "MANUAL_REQUIRED",
          last_error: "COST_UNKNOWN",
        }),
        mockPlan({ plan_id: "roll-e2e-waiting", status: "WAITING_EXEC_BAR" }),
      ]),
    );
    await page.goto("/rolls");

    await expect(page.getByTestId("rolls-row")).toHaveCount(2);
    await expect(page.getByText("rb2701 → rb2705").first()).toBeVisible();
    await expect(page.getByText("需人工处理").first()).toBeVisible();
    await expect(page.getByText("部分持仓缺少柜台均价").first()).toBeVisible();

    // Naive UI 下拉是虚拟列表（无 role=option），只操作已渲染窗口内的选项。
    await page.getByTestId("rolls-status-filter").locator(".n-base-selection").click();
    await page.locator(".n-base-select-option").filter({ hasText: "等待执行周期" }).first().click();
    await expect(page.getByTestId("rolls-row")).toHaveCount(1);
    await expect(page.getByText("rb2701 → rb2705")).toHaveCount(1);
    await expect(page.getByText("等待执行周期").first()).toBeVisible();
    // 统计卡必须覆盖等待重试，且总数与列表口径一致。
    await expect(page.getByText("等待重试", { exact: true })).toBeVisible();
    await expect(page.getByText("共 1 条")).toBeVisible();

    await page.getByTestId("rolls-refresh").click();
    await expect(page.getByTestId("rolls-row")).toHaveCount(1);
    expect(state.creates.length).toBe(0);
    expect(errors).toEqual([]);
  });

  test("盘前计划与盘后漏检兜底计划显式区分并标异常", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    await installRollsMock(
      page,
      baseState([
        mockPlan({
          plan_id: "roll-e2e-preopen",
          status: "WAITING_EXEC_BAR",
          trigger_source: "live_preopen",
          abnormal_reason: null,
        }),
        mockPlan({
          plan_id: "roll-e2e-fallback",
          status: "WAITING_EXEC_BAR",
          trigger_source: "validated_event",
          abnormal_reason: "PREOPEN_MISSED_FALLBACK",
        }),
      ]),
    );
    await page.goto("/rolls");

    await expect(page.getByTestId("rolls-row")).toHaveCount(2);
    await expect(page.getByText("盘前主力检测")).toBeVisible();
    await expect(page.getByText("盘后补检换月")).toBeVisible();
    const abnormalTag = page.getByTestId("rolls-abnormal-tag");
    await expect(abnormalTag).toHaveCount(1);
    await expect(abnormalTag).toHaveAttribute("title", "盘前漏检，16:30 盘后补检（晚于首段）");

    await page.getByTestId("rolls-row").filter({ hasText: "盘后补检换月" }).getByTestId("rolls-detail").click();
    await expect(page.getByTestId("rolls-detail-abnormal-tag")).toContainText("异常：盘前漏检，16:30 盘后补检（晚于首段）");
    expect(errors).toEqual([]);
  });

  test("加载失败时保留错误态，不冒充空态", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    await installRollsMock(page, baseState([], false, true));
    await page.goto("/rolls");

    await expect(page.getByTestId("rolls-error")).toBeVisible();
    await expect(page.getByTestId("rolls-error-block")).toBeVisible();
    await expect(page.getByTestId("rolls-retry")).toBeVisible();
    await expect(page.getByText("暂无换月计划")).toHaveCount(0);
    await expect(page.getByTestId("rolls-empty")).toHaveCount(0);
    await expect(page.getByTestId("rolls-empty-create")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "预检 / 创建计划" })).toBeDisabled();
    expect(errors).toEqual([]);
  });

  test("详情抽屉展示腿/成本/风险与操作入口", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    const state = baseState([
      mockPlan({ plan_id: "roll-e2e-manual", status: "MANUAL_REQUIRED" }),
      mockPlan({ plan_id: "roll-e2e-waiting", status: "WAITING_EXEC_BAR" }),
    ]);
    await installRollsMock(page, state);
    await page.goto("/rolls");

    await page.getByTestId("rolls-row").filter({ hasText: "rb2701 → rb2705" }).first().click();
    await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
    await expect(page.getByText("平旧").first()).toBeVisible();
    await expect(page.getByText("开新").first()).toBeVisible();
    await expect(page.getByText("重建保护单").first()).toBeVisible();
    // 成本/持仓构成默认折叠：展开后成本字段的 NOT_APPLICABLE 显示“不适用”。
    await expect(page.getByTestId("rolls-detail-secondary")).not.toHaveAttribute("open");
    await page.getByTestId("rolls-detail-secondary-toggle").click();
    await expect(page.getByText("不适用").first()).toBeVisible();
    await expect(page.getByText("超过策略单品种上限，已缩量")).toBeVisible();
    await expect(page.getByTestId("rolls-detail-resolve")).toBeVisible();
    await expect(page.getByTestId("rolls-detail-retry")).toBeVisible();
    await expect(page.getByTestId("rolls-detail-cancel")).toHaveCount(0);

    // 人工解决：原因必填，前端拦截并给出中文提示。
    await page.getByTestId("rolls-detail-resolve").click();
    await page.getByTestId("rolls-action-submit").click();
    await expect(page.getByTestId("rolls-action-error")).toContainText("请填写人工解决原因");
    await page.getByTestId("rolls-action-submit").click();
    // 第二次点击仍是空原因（未输入），不会发请求。
    expect(state.actions).toEqual([]);
    await page.locator(".n-modal").getByRole("button", { name: "取消" }).last().click();

    // 等待执行周期 的计划：可取消，不可重试。
    await page.locator(".n-drawer-header__close").click();
    await expect(page.getByTestId("rolls-detail-body")).toHaveCount(0);
    await page.locator('[data-plan-id="roll-e2e-waiting"]').getByTestId("rolls-detail").click();
    await expect(page.getByTestId("rolls-detail-cancel")).toBeVisible();
    await expect(page.getByTestId("rolls-detail-retry")).toHaveCount(0);
    expect(errors).toEqual([]);
  });

  test("深链 plan_id 自动打开详情抽屉（保护单/策略/持仓标记跳转）", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    await installRollsMock(
      page,
      baseState([mockPlan({ plan_id: "roll-e2e-manual", status: "MANUAL_REQUIRED" }), mockPlan({ plan_id: "roll-e2e-waiting", status: "WAITING_EXEC_BAR" })]),
    );
    // 列表未就绪也应按 id 打开详情；刷新轮询不得把抽屉反复重开。
    await page.goto("/rolls?plan_id=roll-e2e-waiting");

    await expect(page.getByTestId("rolls-detail-body")).toBeVisible();
    await expect(page.getByText("换月计划 · rb").first()).toBeVisible();
    await expect(page.getByTestId("rolls-detail-cancel")).toBeVisible();
    expect(errors).toEqual([]);
  });

  test("409 预检阻断展示中文原因与真实创建二次确认", async ({ page }) => {
    const errors = collectPageErrors(page);
    await login(page);
    await installAccountMock(page);
    await installRollsMock(page, baseState([], true));
    await page.goto("/rolls");

    await page.getByTestId("rolls-open-create").click();
    await page.getByTestId("rolls-form-symbol").locator("input").fill("rb");
    await page.getByTestId("rolls-form-old").locator("input").fill("rb2701");
    await page.getByTestId("rolls-form-new").locator("input").fill("rb2705");
    await page.getByTestId("rolls-form-preview").click();

    await expect(page.getByTestId("rolls-blocked-reasons")).toBeVisible();
    await expect(page.getByTestId("rolls-blocked-reasons")).toContainText("旧合约无持仓");
    await expect(page.getByTestId("rolls-form-error")).toContainText("换月预检未通过");
    // 不允许把后端 JSON 原文展示给用户。
    await expect(page.locator("body")).not.toContainText('"code"');
    await expect(page.locator("body")).not.toContainText('"detail"');

    // 关闭 dry_run → 真实创建必须二次确认，文案明确“只生成计划，不在收盘后下单”。
    await page.getByTestId("rolls-form-dry-run").click();
    await page.getByTestId("rolls-form-create").click();
    await expect(page.getByTestId("rolls-create-confirm-modal")).toBeVisible();
    await expect(page.getByTestId("rolls-create-confirm-summary")).toContainText("不在收盘后下单");
    await page.locator(".n-modal").getByRole("button", { name: "取消" }).last().click();
    await expect(page.getByTestId("rolls-create-confirm-modal")).toHaveCount(0);
    expect(errors).toEqual([]);
  });
});
