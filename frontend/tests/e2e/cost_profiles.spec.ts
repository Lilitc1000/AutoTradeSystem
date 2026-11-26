/** E2E：成本配置页 `/settings/costs`（Wave RC-C1，设计 §10 / W-RC-C14 前端部分）。
 *
 *  隔离 lane（`scripts/test/run_e2e.sh`）用真实登录 + 真实前端，但品种/成本接口
 *  用 `page.route` mock（不依赖真实 seed 数据，不碰生产）：
 *  - admin：列表（当前版本/历史/基准未校准提示/可读费率/未配置发现）、新增版本成功；
 *  - 普通用户：不可访问（被重定向总览）、NAV 无成本配置、不能新增；
 *  - 无数据空态、加载失败错误态 + 重试；
 *  - 表单必填/非负/日期校验（就近 feedback），409 结构化错误在弹窗内显示中文；
 *  - 提交中禁止 Esc/关闭图标/取消，防止重复提交或半途关窗。
 *  账号上下文沿用真实 /me；普通用户用例只把 /me 换成 role=user 后 reload。
 */
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import type {
  CommissionMode,
  CostProfileVersionView,
  CostSource,
} from "../../src/api/cost_profiles";
import { login } from "./e2e_helpers";

const INSTRUMENTS = [
  { symbol: "rb", name: "螺纹钢", exchange: "SHFE" },
  { symbol: "cu", name: "沪铜", exchange: "SHFE" },
  { symbol: "zz", name: "未配置品种", exchange: "DCE" },
  { symbol: "ag", name: "沪银", exchange: "SHFE" },
];

function version(overrides: Partial<CostProfileVersionView> = {}): CostProfileVersionView {
  return {
    symbol: "rb",
    effective_from: "2026-01-01",
    exchange: "SHFE",
    commission_mode: "BY_NOTIONAL",
    open_per_lot: "0",
    open_rate: "0.0001",
    close_per_lot: "0",
    close_rate: "0.0001",
    close_today_per_lot: null,
    close_today_rate: null,
    close_yesterday_per_lot: null,
    close_yesterday_rate: null,
    broker_per_lot_fee: "0.01",
    broker_rate: "0",
    min_commission_per_order: "0",
    margin_exchange_rate: "0.12",
    margin_broker_rate: null,
    margin_holiday_rate: null,
    margin_holiday_multiplier: "1",
    slippage_mode: "NONE",
    slippage_value: "0",
    source: "EXCHANGE_DEFAULT",
    version: 1,
    note: "交易所基准，待按结算单校准。",
    created_by: "seed",
    created_at: "2026-01-01T09:00:00",
    ...overrides,
  };
}

interface MockState {
  versionsBySymbol: Record<string, CostProfileVersionView[]>;
  versionsStatus: number | null;
  /** 指定品种的版本查询返回 500，用于部分失败重试。 */
  failSymbols: string[];
  postStatus: number | null;
  postDetail: unknown;
  /** 非 null 时 POST 挂起，直到测试调用 release()；用于验证提交中禁关闭。 */
  postGate: { promise: Promise<void> } | null;
  created: Record<string, unknown> | null;
  createdSymbol: string | null;
  versionRequests: string[];
}

function defaultState(): MockState {
  return {
    versionsBySymbol: {
      rb: [
        version({ version: 2, effective_from: "2026-10-01", source: "EXCHANGE_DEFAULT" }),
        version({ version: 1, effective_from: "2026-01-01", source: "BROKER_SETTLEMENT" }),
      ],
      cu: [
        version({
          symbol: "cu",
          version: 1,
          effective_from: "2026-03-01",
          exchange: "SHFE",
          commission_mode: "PER_LOT",
          open_per_lot: "3",
          close_per_lot: "3",
          open_rate: "0",
          close_rate: "0",
          margin_exchange_rate: "0.1",
          margin_broker_rate: "0.11",
          source: "BROKER_SETTLEMENT",
          note: "券商结算单 2026-03。",
        }),
      ],
      zz: [],
    },
    versionsStatus: null,
    failSymbols: [],
    postStatus: null,
    postDetail: null,
    postGate: null,
    created: null,
    createdSymbol: null,
    versionRequests: [],
  };
}

async function installCostMock(page: Page, state: MockState): Promise<void> {
  await page.route("**/api/market/instruments", (route: Route) =>
    route.fulfill({ json: { instruments: INSTRUMENTS } }),
  );
  await page.route("**/api/cost-profiles**", async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;

    const versionsMatch = /^\/api\/cost-profiles\/([^/]+)\/versions$/.exec(path);
    if (versionsMatch && request.method() === "GET") {
      const symbol = decodeURIComponent(versionsMatch[1]);
      state.versionRequests.push(symbol);
      if (state.versionsStatus !== null || state.failSymbols.includes(symbol)) {
        return route.fulfill({
          status: state.versionsStatus ?? 500,
          json: { detail: { code: "COST_PROFILE_INCOMPLETE", message: "mock 加载失败", context: {} } },
        });
      }
      return route.fulfill({
        json: { symbol, versions: state.versionsBySymbol[symbol] ?? [] },
      });
    }

    const createMatch = /^\/api\/cost-profiles\/([^/]+)$/.exec(path);
    if (createMatch && request.method() === "POST") {
      if (state.postGate) await state.postGate.promise;
      const body = (request.postDataJSON() as Record<string, unknown>) ?? {};
      state.created = body;
      state.createdSymbol = decodeURIComponent(createMatch[1]);
      if (state.postStatus !== null) {
        return route.fulfill({ status: state.postStatus ?? 500, json: state.postDetail });
      }
      const symbol = state.createdSymbol;
      const row = version({
        symbol,
        effective_from: String(body.effective_from),
        exchange: String(body.exchange),
        commission_mode: (body.commission_mode as CommissionMode) ?? "PER_LOT",
        source: (body.source as CostSource) ?? "MANUAL",
        open_per_lot: String(body.open_per_lot ?? "0"),
        open_rate: String(body.open_rate ?? "0"),
        close_today_per_lot:
          typeof body.close_today_per_lot === "string" ? body.close_today_per_lot : null,
        margin_exchange_rate: String(body.margin_exchange_rate),
        version: (state.versionsBySymbol[symbol]?.length ?? 0) + 1,
        note: typeof body.note === "string" ? body.note : null,
        created_by: "e2e",
        created_at: "2026-11-21T10:00:00",
      });
      state.versionsBySymbol[symbol] = [row, ...(state.versionsBySymbol[symbol] ?? [])];
      return route.fulfill({ status: 201, json: row });
    }

    return route.continue();
  });
}

async function selectSymbol(modal: Locator, page: Page, text: string): Promise<void> {
  await modal.getByTestId("cost-symbol").click();
  await page.locator(".n-base-select-option").filter({ hasText: text }).first().click();
}

async function fillDate(modal: Locator, date: string): Promise<void> {
  const input = modal.getByTestId("cost-effective-from").locator("input");
  await input.fill(date);
  await input.press("Enter");
}

test.describe("成本配置页：列表与新增（admin）", () => {
  test("展示校准状态/可读费率/未配置桶，页头统计与历史可展开", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();

    const summary = page.getByTestId("cost-summary");
    await expect(summary).toContainText("已校准 1");
    await expect(summary).toContainText("基准未校准 1");
    await expect(summary).toContainText("未配置 2");
    await expect(summary).toContainText("部分失败 0");

    const rb = page.locator('[data-testid="cost-row"][data-symbol="rb"]');
    await expect(rb).toBeVisible();
    await expect(rb.getByTestId("cost-source-tag")).toHaveText("基准未校准");
    await expect(rb).toContainText("v2");
    await expect(rb).toContainText("生效 2026-10-01");
    // 比例费率不再裸展示 0.0001。
    await expect(rb).toContainText("开仓0.01%（成交额 · 万1）");
    await expect(rb).not.toContainText("0.0001");
    // 缺桶明确 fail-closed，不用 “—” 冒充不适用。
    await expect(rb).toContainText("平今未配置（fail-closed）");
    await expect(rb).toContainText("保证金交易所 12%");
    await expect(rb).toContainText("滑点无（0）");
    await expect(rb.getByTestId("cost-ex-default")).toBeVisible();
    await expect(rb.getByTestId("cost-ex-default")).toContainText("0.01 元/手");

    const cu = page.locator('[data-testid="cost-row"][data-symbol="cu"]');
    await expect(cu.getByTestId("cost-source-tag")).toHaveText("已校准");
    await expect(cu).toContainText("按手");
    await expect(cu).toContainText("开仓3 元/手");
    await expect(cu).toContainText("券商 11%");
    await expect(cu.getByTestId("cost-ex-default")).toHaveCount(0);

    // 未配置品种（zz）不伪造默认行；默认不渲染，统计与筛选可发现。
    await expect(page.getByTestId("cost-row")).toHaveCount(2);
    await expect(page.getByTestId("cost-row-missing")).toHaveCount(0);
    await expect(page.getByTestId("cost-partial-warning")).toContainText("尚未配置成本版本");

    await rb.getByTestId("cost-history-toggle").click();
    const history = rb.getByTestId("cost-history");
    await expect(history).toBeVisible();
    await expect(history).toContainText("v2");
    await expect(history).toContainText("v1");
    await expect(history).toContainText("券商结算单");
    await expect(history).toContainText("已校准");
    await expect(history).toContainText("seed");
  });

  test("仅看未配置/搜索可发现未配置品种，补录自动带交易所", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);

    await page.getByTestId("cost-only-missing").click();
    await expect(page.getByTestId("cost-row")).toHaveCount(0);
    const missing = page.locator('[data-testid="cost-row-missing"][data-symbol="zz"]');
    await expect(missing).toBeVisible();
    await expect(missing).toContainText("未配置（fail-closed）");
    await expect(missing).toContainText("DCE");

    await missing.getByTestId("cost-add-missing").click();
    const modal = page.getByTestId("cost-create-modal");
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("cost-symbol")).toContainText("zz");
    await expect(modal.getByTestId("cost-exchange").locator("input")).toHaveValue("DCE");
    await modal.getByTestId("cost-cancel").click();
    await expect(modal).toBeHidden();

    // 取消“仅看未配置”后，搜索同样能发现未配置品种。
    await page.getByTestId("cost-only-missing").click();
    await page.getByTestId("cost-search").locator("input").fill("zz");
    await expect(page.locator('[data-testid="cost-row-missing"][data-symbol="zz"]')).toBeVisible();
    await page.getByTestId("cost-search").locator("input").fill("沪铜");
    await expect(page.getByTestId("cost-row")).toHaveCount(1);
    await expect(page.getByTestId("cost-row")).toContainText("cu");
  });

  test("新增版本提交结构化字段并刷新列表", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);

    await page.getByTestId("cost-add").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新增成本版本" });
    await expect(modal).toBeVisible();

    await selectSymbol(modal, page, "ag 沪银");
    await fillDate(modal, "2026-12-01");
    await expect(modal.getByTestId("cost-exchange").locator("input")).toHaveValue("SHFE");
    await modal.getByTestId("cost-margin-exchange-rate").locator("input").fill("0.13");
    await modal.getByTestId("cost-open-per-lot").locator("input").fill("3");
    await modal.getByTestId("cost-close-today-per-lot").locator("input").fill("1.5");
    await modal.getByTestId("cost-note").locator("textarea").fill("E2E：交易所公告 2026-12");

    await modal.getByTestId("cost-submit").click();
    await expect(modal).toBeHidden();

    const created = state.created;
    expect(created).not.toBeNull();
    expect(state.createdSymbol).toBe("ag");
    expect(created).toMatchObject({
      effective_from: "2026-12-01",
      exchange: "SHFE",
      commission_mode: "PER_LOT",
      margin_exchange_rate: "0.13",
      open_per_lot: "3",
      close_today_per_lot: "1.5",
      source: "MANUAL",
      slippage_mode: "NONE",
      slippage_value: "0",
      note: "E2E：交易所公告 2026-12",
    });

    const ag = page.locator('[data-testid="cost-row"][data-symbol="ag"]');
    await expect(ag).toBeVisible();
    await expect(ag).toContainText("2026-12-01");
    await expect(ag).toContainText("手工");
    await expect(page.getByTestId("cost-row")).toHaveCount(3);
    // 新增后未配置统计同步减少（ag 已配置，剩 zz）。
    await expect(page.getByTestId("cost-summary")).toContainText("未配置 1");
  });

  test("表单就近显示必填/非法数字/日期错误，并拦截早于最新版本", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);

    await page.getByTestId("cost-add").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新增成本版本" });
    const error = modal.getByTestId("cost-form-error");

    await modal.getByTestId("cost-submit").click();
    await expect(error).toContainText("请选择品种代码");
    await expect(modal.locator(".n-form-item-feedback").first()).toContainText("请选择品种代码");

    await selectSymbol(modal, page, "rb 螺纹钢");
    await expect(modal.getByTestId("cost-exchange").locator("input")).toHaveValue("SHFE");
    await fillDate(modal, "2026-12-01");
    await modal.getByTestId("cost-margin-exchange-rate").locator("input").fill("0.13");
    await modal.getByTestId("cost-open-per-lot").locator("input").fill("-1");
    await modal.getByTestId("cost-submit").click();
    await expect(error).toContainText("开仓每手费必须是非负数字");
    await expect(modal.locator(".n-form-item-feedback").filter({ hasText: "开仓每手费必须是非负数字" })).toBeVisible();

    await modal.getByTestId("cost-open-per-lot").locator("input").fill("0");
    // 早于最新版本 2026-10-01：日期选择器禁用该范围，手输也必须在提交时被拦截。
    await fillDate(modal, "2026-09-01");
    await modal.getByTestId("cost-submit").click();
    await expect(error).toContainText("生效日");
    expect(state.created).toBeNull();
  });

  test("提交中禁止 Esc/关闭图标/取消，完成后才关闭", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();

    let release: () => void = () => {};
    state.postGate = {
      promise: new Promise<void>((resolve) => {
        release = resolve;
      }),
    };

    await page.getByTestId("cost-add").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新增成本版本" });
    await selectSymbol(modal, page, "ag 沪银");
    await fillDate(modal, "2026-12-01");
    await modal.getByTestId("cost-margin-exchange-rate").locator("input").fill("0.13");
    await modal.getByTestId("cost-submit").click();

    await expect(modal.getByTestId("cost-submit")).toHaveClass(/n-button--loading/);
    await page.keyboard.press("Escape");
    await expect(modal).toBeVisible();
    await expect(modal.locator(".n-card-header__close")).toHaveCount(0);
    await expect(modal.getByTestId("cost-cancel")).toBeDisabled();

    release();
    await expect(modal).toBeHidden();
    await expect(state.created).not.toBeNull();
  });

  test("409 重叠错误显示中文提示，弹窗不直出原始 JSON", async ({ page }) => {
    const state = defaultState();
    state.postStatus = 409;
    state.postDetail = {
      detail: {
        code: "COST_PROFILE_OVERLAP",
        message: "rb 已存在 2026-10-01 版本，新版本 effective_from 必须更晚",
        context: { latest_effective_from: "2026-10-01" },
      },
    };
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);

    await page.getByTestId("cost-add").click();
    const modal = page.locator(".n-modal").filter({ hasText: "新增成本版本" });
    await selectSymbol(modal, page, "rb 螺纹钢");
    await fillDate(modal, "2026-12-01");
    await modal.getByTestId("cost-margin-exchange-rate").locator("input").fill("0.13");
    await modal.getByTestId("cost-submit").click();

    const error = modal.getByTestId("cost-form-error");
    await expect(error).toBeVisible();
    await expect(error).toContainText("新版本 effective_from 必须更晚");
    await expect(error).toContainText("生效日必须晚于该品种最新版本");
    await expect(error).not.toContainText("{");
    await expect(modal).toBeVisible();
  });
});

test.describe("成本配置页：普通用户不可访问", () => {
  test("直达被重定向到总览，侧栏无入口且不能新增", async ({ page }) => {
    const state = defaultState();
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);

    // 播种账号是 admin：只替换 /me 后 reload，验证真实前端角色分支。
    await page.route(/\/api\/auth\/me$/, (route) =>
      route.fulfill({
        json: { id: 1, username: "e2e_cost_reader", role: "user", live_enabled: false },
      }),
    );
    await page.reload();

    // reload 后守卫按 /me 的 role 拦截 /settings/costs，落到总览。
    await expect(page).toHaveURL(/\/dashboard$/);
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toHaveCount(0);
    await expect(page.locator(".nav-item").filter({ hasText: "成本配置" })).toHaveCount(0);
    await expect(page.getByTestId("cost-add")).toHaveCount(0);

    // 手动输入地址也不能直达只读页。
    await page.goto("/settings/costs");
    await expect(page).toHaveURL(/\/dashboard$/);
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toHaveCount(0);
  });
});

test.describe("成本配置页：空态与错误态", () => {
  test("无任何已配置品种时显示空态与 fail-closed 文案", async ({ page }) => {
    const state = defaultState();
    state.versionsBySymbol = { rb: [], cu: [], zz: [] };
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();

    await expect(page.getByTestId("cost-empty")).toBeVisible();
    await expect(page.getByTestId("cost-empty")).toContainText("还没有任何品种的成本配置");
    await expect(page.getByTestId("cost-empty")).toContainText("fail-closed");
    await expect(page.getByTestId("cost-partial-warning")).toContainText("尚未配置成本版本");
    await expect(page.getByTestId("cost-row")).toHaveCount(0);
    await expect(page.getByTestId("cost-summary")).toContainText("未配置 4");
  });

  test("部分品种版本加载失败显示可重试警告", async ({ page }) => {
    const state = defaultState();
    state.failSymbols = ["cu"];
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();

    await expect(page.getByTestId("cost-row")).toHaveCount(1);
    const warning = page.getByTestId("cost-partial-warning");
    await expect(warning).toContainText("加载失败");
    await expect(page.getByTestId("cost-summary")).toContainText("部分失败 1");

    state.failSymbols = [];
    await page.getByTestId("cost-partial-retry").click();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);
    await expect(page.getByTestId("cost-partial-warning")).not.toContainText("加载失败");
  });

  test("全部版本加载失败显示错误态与部分失败统计，重试后恢复列表", async ({ page }) => {
    const state = defaultState();
    state.versionsStatus = 500;
    await login(page);
    await installCostMock(page, state);
    await page.goto("/settings/costs");
    await expect(page.getByRole("heading", { name: "成本配置", level: 1 })).toBeVisible();

    const error = page.getByTestId("cost-error");
    await expect(error).toBeVisible();
    await expect(error).not.toContainText("{");
    await expect(error).not.toContainText("detail");
    await expect(page.getByTestId("cost-row")).toHaveCount(0);
    await expect(page.getByTestId("cost-summary")).toContainText("部分失败 4");

    state.versionsStatus = null;
    await page.getByTestId("cost-retry").click();
    await expect(page.getByTestId("cost-row")).toHaveCount(2);
    await expect(page.getByTestId("cost-error")).toHaveCount(0);
    await expect(page.getByTestId("cost-summary")).toContainText("部分失败 0");
  });
});
