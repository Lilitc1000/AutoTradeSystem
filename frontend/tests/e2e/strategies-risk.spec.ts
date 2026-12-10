/** S-08 / R-10 策略级保证金风控 E2E。
 *
 *  验收依据：`docs/features/system-trading.md`「R-10 策略级保证金风控」与 `requirements/current.md` S-08：
 *  - 默认值 30% / 90%，来源 risk_source=default；
 *  - 保存新版本后 params.risk 生效并读回（25% + 总持仓 null）；
 *  - 非法值被拒，表单内显示中文提示，不回显 API 原文；
 *  - risk_editable=false 时只读。
 *
 *  数据策略：前三个用例通过真实 API 创建独立策略（无实例、不启动交易链路、
 *  不依赖 CTP/实盘），用例结束按 id 删除策略（版本随策略级联删除）。
 *  `risk_editable=false` 需要真实运行实例，而启动实例会触发交易链路，故该用例
 *  用 page.route mock 详情（与后端 pytest 的守卫测试互补），测试名已标注。
 */
import { expect, test, type Page } from "@playwright/test";
import { login } from "./e2e_helpers";

const CODE = [
  '"""E2E 策略：仅用于 R-10 UI 验收，不会被加载或执行。"""',
  "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar",
  "",
  "class E2eRiskStrategy(Strategy):",
  '    name = "e2e-risk"',
  '    supported_intervals = ("15m",)',
  "    params_schema = {}",
  "",
  "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:",
  "        return None",
].join("\n");

/** CODE 契约必须带 PLAN + code.entrypoints；旧纯 code 路径会落成 LEGACY
 *  （历史策略只读），风控表单因此被禁用。E2E 建策略必须走新契约。 */
const PLAN = {
  schema_version: 1,
  source: "custom_code",
  universe: { mode: "symbols", symbols: ["rb"] },
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [
    {
      id: "demo",
      name: "E2E 风控",
      summary: "E2E only",
      execution: { timeframe: "1m", mode: "next_open" },
    },
  ],
};

const CODE_ENTRYPOINTS = { demo: "E2eRiskStrategy" };

const READONLY_DETAIL = {
  id: 999001,
  strategy_id: "e2e-risk-readonly",
  name: "E2E 只读风控策略",
  type: "USER",
  universe: ["rb"],
  status: "READY",
  created_at: "2026-11-01T09:00:00",
  current_version: 1,
  code: CODE,
  params_schema: {},
  risk_limits: { max_symbol_margin_pct: "0.3", max_total_margin_pct: "0.9" },
  risk_source: "default",
  risk_editable: false,
  versions: [
    {
      version: 1,
      params: {},
      code: CODE,
      code_hash: "abcdef1234567890",
      params_schema: {},
      changelog: "初始版本",
      created_at: "2026-11-01T09:00:00",
    },
  ],
};

function symbolInput(page: Page) {
  return page.getByTestId("risk-symbol-percent").locator("input");
}

function totalInput(page: Page) {
  return page.getByTestId("risk-total-percent").locator("input");
}

async function createStrategy(page: Page, label: string): Promise<string> {
  const resp = await page.request.post("/api/strategies", {
    data: {
      name: `E2E R-10 ${label}`,
      mode: "CODE",
      plan: PLAN,
      source_code: CODE,
      code: { entrypoints: CODE_ENTRYPOINTS },
      params_schema: {},
      universe: ["rb"],
      params: {},
    },
  });
  expect(resp.status(), `创建策略失败：${await resp.text()}`).toBe(200);
  const body = (await resp.json()) as { strategy_id: string };
  expect(body.strategy_id).toMatch(/^stg-/);
  return body.strategy_id;
}

async function fetchDetail(page: Page, strategyId: string) {
  const resp = await page.request.get(`/api/strategies/${encodeURIComponent(strategyId)}`);
  expect(resp.ok()).toBeTruthy();
  return (await resp.json()) as {
    current_version: number;
    versions: unknown[];
    risk_source: string;
    risk_editable: boolean;
    risk_limits: { max_symbol_margin_pct: string | null; max_total_margin_pct: string | null };
  };
}

async function openRiskDetail(page: Page, strategyId: string) {
  await page.goto(`/strategies/${encodeURIComponent(strategyId)}`);
  const form = page.getByTestId("risk-limit-form");
  await expect(form).toBeVisible();
  return form;
}

test.describe("策略详情：R-10 保证金风控（S-08）", () => {
  let createdIds: string[] = [];

  test.beforeEach(async ({ page }) => {
    createdIds = [];
    await login(page);
  });

  // 自己清理本用例创建的策略（无实例时可删；版本随策略删除）。
  test.afterEach(async ({ page }) => {
    for (const id of createdIds) {
      try {
        const resp = await page.request.delete(
          `/api/strategies/${encodeURIComponent(id)}`,
        );
        if (resp.status() !== 200 && resp.status() !== 404) {
          console.warn(`清理策略 ${id} 失败：${resp.status()} ${await resp.text()}`);
        }
      } catch (e) {
        console.warn(`清理策略 ${id} 异常：${e instanceof Error ? e.message : String(e)}`);
      }
    }
    createdIds = [];
  });

  test("默认显示单品种 30% / 总持仓 90%，来源为默认值且可编辑", async ({ page }) => {
    const id = await createStrategy(page, "默认值");
    createdIds.push(id);

    const form = await openRiskDetail(page, id);
    await expect(symbolInput(page)).toHaveValue(/^30(\.00)?$/);
    await expect(totalInput(page)).toHaveValue(/^90(\.00)?$/);
    await expect(form.getByText("默认值（版本未配置）")).toBeVisible();
    await expect(form.getByText("默认 30% / 90%")).toBeVisible();
    await expect(page.getByTestId("risk-readonly")).toHaveCount(0);

    await expect(symbolInput(page)).toBeEnabled();
    await expect(totalInput(page)).toBeEnabled();
    await expect(page.getByTestId("risk-symbol-enabled")).not.toHaveClass(
      /n-switch--disabled/,
    );
    await expect(page.getByTestId("risk-total-enabled")).not.toHaveClass(
      /n-switch--disabled/,
    );

    // 数据层核对默认来源与生效值。
    const detail = await fetchDetail(page, id);
    expect(detail.risk_source).toBe("default");
    expect(detail.risk_editable).toBe(true);
    expect(Number(detail.risk_limits.max_symbol_margin_pct)).toBeCloseTo(0.3, 6);
    expect(Number(detail.risk_limits.max_total_margin_pct)).toBeCloseTo(0.9, 6);
  });

  test("编辑 25% 并关闭总持仓，保存提交 0.25/null 且读回生效", async ({ page }) => {
    const id = await createStrategy(page, "保存");
    createdIds.push(id);

    const versionsPath = `/api/strategies/${encodeURIComponent(id)}/versions`;
    let posted: Record<string, unknown> | null = null;
    page.on("request", (request) => {
      if (request.method() !== "POST") return;
      if (new URL(request.url()).pathname !== versionsPath) return;
      posted = request.postDataJSON() as Record<string, unknown>;
    });

    const form = await openRiskDetail(page, id);
    const symbol = symbolInput(page);
    await symbol.fill("25");
    await symbol.press("Tab");
    await expect(symbol).toHaveValue(/^25(\.00)?$/);

    const totalSwitch = page.getByTestId("risk-total-enabled");
    await expect(totalSwitch).toHaveAttribute("aria-checked", "true");
    await totalSwitch.click();
    await expect(totalSwitch).toHaveAttribute("aria-checked", "false");
    await expect(form.getByText("已关闭（保存为 null）")).toBeVisible();
    await expect(totalInput(page)).toBeDisabled();

    await expect(page.getByRole("button", { name: "保存新版本" })).toBeEnabled();
    await page.getByRole("button", { name: "保存新版本" }).click();
    await expect(page.getByText("新版本已保存，并设为当前版本")).toBeVisible();

    await expect.poll(() => posted).not.toBeNull();
    const body = posted as unknown as { params: Record<string, unknown> };
    expect(body.params.risk).toEqual({
      max_symbol_margin_pct: "0.25",
      max_total_margin_pct: null,
    });

    // 读回：刷新页面走真实 GET 详情，确认版本来源与生效值。
    await page.reload();
    const reloaded = page.getByTestId("risk-limit-form");
    await expect(reloaded).toBeVisible();
    await expect(reloaded.getByText("当前版本配置")).toBeVisible();
    await expect(symbolInput(page)).toHaveValue(/^25(\.00)?$/);
    await expect(page.getByTestId("risk-total-enabled")).toHaveAttribute(
      "aria-checked",
      "false",
    );
    await expect(reloaded.getByText("已关闭（保存为 null）")).toBeVisible();
    await expect(totalInput(page)).toBeDisabled();

    const detail = await fetchDetail(page, id);
    expect(detail.current_version).toBe(2);
    expect(detail.risk_source).toBe("version");
    expect(detail.risk_limits).toEqual({
      max_symbol_margin_pct: "0.25",
      max_total_margin_pct: null,
    });
  });

  test("非法值被拒并显示表单内中文错误，不回显 API 原文", async ({ page }) => {
    const id = await createStrategy(page, "非法值");
    createdIds.push(id);

    // 1) 真实后端：params.risk=0 → 422 RISK_CONFIG_INVALID，版本不落库。
    const invalid = await page.request.post(
      `/api/strategies/${encodeURIComponent(id)}/versions`,
      {
        data: {
          mode: "CODE",
          plan: PLAN,
          source_code: CODE,
          code: { entrypoints: CODE_ENTRYPOINTS },
          params_schema: {},
          params: {
            risk: { max_symbol_margin_pct: "0", max_total_margin_pct: "0.9" },
          },
          changelog: "非法风控值",
        },
      },
    );
    expect(invalid.status()).toBe(422);
    const invalidBody = (await invalid.json()) as { detail?: { code?: string } };
    expect(invalidBody.detail?.code).toBe("RISK_CONFIG_INVALID");
    const afterInvalid = await fetchDetail(page, id);
    expect(afterInvalid.current_version).toBe(1);
    expect(afterInvalid.versions).toHaveLength(1);

    // 2) 前端本地校验：清空后保存不发请求，直接显示中文提示。
    const versionsPath = `/api/strategies/${encodeURIComponent(id)}/versions`;
    let saveRequests = 0;
    page.on("request", (request) => {
      if (request.method() !== "POST") return;
      if (new URL(request.url()).pathname !== versionsPath) return;
      saveRequests += 1;
    });
    await openRiskDetail(page, id);
    const symbol = symbolInput(page);
    await symbol.fill("");
    await symbol.press("Tab");
    await page.getByRole("button", { name: "保存新版本" }).click();
    const riskError = page.getByTestId("risk-error");
    await expect(riskError).toBeVisible();
    await expect(riskError).toContainText("单品种保证金占比");
    await expect(riskError).toContainText("请填写百分比");
    expect(saveRequests).toBe(0);

    // 3) 后端拒绝时表单显示中文映射，不显示 API 原文/错误码/字段名。
    await page.route(new RegExp(`/api/strategies/${id}/versions$`), (route) =>
      route.fulfill({
        status: 422,
        json: {
          detail: {
            code: "RISK_CONFIG_INVALID",
            message: "max_symbol_margin_pct 必须在 (0, 1] 区间",
            context: { field: "max_symbol_margin_pct" },
          },
        },
      }),
    );
    await symbol.fill("30");
    await symbol.press("Tab");
    await page.getByRole("button", { name: "保存新版本" }).click();
    await expect(riskError).toBeVisible();
    await expect(riskError).toContainText("保证金占比配置无效");
    await expect(riskError).not.toContainText("API ");
    await expect(riskError).not.toContainText("RISK_CONFIG_INVALID");
    await expect(riskError).not.toContainText("max_symbol_margin_pct");

    // 后端 0 被拒且版本未落库，策略仍是初始版本。
    const finalDetail = await fetchDetail(page, id);
    expect(finalDetail.current_version).toBe(1);
    expect(finalDetail.versions).toHaveLength(1);
  });

  test("risk_editable=false 时风控只读（mock 运行中实例，未启动真实交易链路）", async ({
    page,
  }) => {
    await page.route("**/api/strategies/e2e-risk-readonly", (route) =>
      route.fulfill({ json: READONLY_DETAIL }),
    );
    await page.route("**/api/strategies/instances", (route) =>
      route.fulfill({ json: { instances: [] } }),
    );
    await page.route(/\/api\/accounts(\?.*)?$/, async (route) => {
      if (route.request().method() === "GET") {
        return route.fulfill({ json: { accounts: [] } });
      }
      return route.continue();
    });

    await page.goto("/strategies/e2e-risk-readonly");
    const form = page.getByTestId("risk-limit-form");
    await expect(form).toBeVisible();

    const readonly = page.getByTestId("risk-readonly");
    await expect(readonly).toBeVisible();
    await expect(readonly).toContainText("停止实例后可修改");

    await expect(symbolInput(page)).toHaveValue(/^30(\.00)?$/);
    await expect(totalInput(page)).toHaveValue(/^90(\.00)?$/);
    await expect(symbolInput(page)).toBeDisabled();
    await expect(totalInput(page)).toBeDisabled();
    await expect(page.getByTestId("risk-symbol-enabled")).toHaveClass(
      /n-switch--disabled/,
    );
    await expect(page.getByTestId("risk-total-enabled")).toHaveClass(
      /n-switch--disabled/,
    );
    await expect(page.getByRole("button", { name: "保存新版本" })).toBeDisabled();
  });
});
