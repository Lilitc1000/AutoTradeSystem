/** UI 类 IMPLEMENTED_UNVERIFIED 离线补证（2026-11-22）。
 *
 *  真实浏览器 + 真实后端（隔离栈 autotrade_test，run_e2e.sh 播种 E2E-W3 账号/结算），
 *  业务接口不做 page.route mock。覆盖：
 *  - R-17.4 结算记录明细（对账/资金/持仓差异）
 *  - R-17.5 权益 Tab 日期预设/自定义切换
 *  - R-17.6 手动文件导入（真实文件 → import-auto → 真实后端）
 *  - F-22 详情刷新、F-25 版本代码预览、F-53 删除策略
 *  - U-12/U-13/U-14 策略类型/状态中文文案
 */
import { expect, test, type Page } from "@playwright/test";
import { login, listAccounts, seedAccounts, openTradingDeskTab } from "./e2e_helpers";
import { resolveShotDir } from "./shot_dir";

const SHOT_DIR = resolveShotDir(process.env.UI_ACCEPTANCE_SHOT_DIR ?? process.env.S02_SHOT_DIR, "ui-iu");

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForTimeout(250);
  await page.screenshot({ path: `${SHOT_DIR}/${name}.png`, fullPage: true });
}

async function activateSeededAccount(page: Page): Promise<number> {
  const accounts = await listAccounts(page);
  const { a, b } = seedAccounts(accounts);
  const target = a ?? b;
  expect(target, "E2E-W3 播种账号存在").toBeTruthy();
  const resp = await page.request.post(`/api/accounts/${target!.id}/activate`, { data: {} });
  expect(resp.ok(), `激活 E2E 账号 ${target!.id}`).toBeTruthy();
  return target!.id;
}

test.describe("结算 R-17.4/17.5/17.6（真实后端）", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
    await activateSeededAccount(page);
  });

  test("R-17.5 权益 Tab 日期预设/自定义切换发出带区间的真实请求", async ({ page }) => {
    const requests: string[] = [];
    page.on("request", (req) => {
      if (req.url().includes("/settlements/equity-curve")) requests.push(req.url());
    });
    const resp = page.waitForResponse((r) =>
      r.url().includes("/settlements/equity-curve"),
    );
    await page.goto("/settlements");
    expect((await resp).ok()).toBeTruthy();
    await expect(page.getByTestId("settlements-range")).toBeVisible();
    expect(requests.length).toBeGreaterThan(0);
    expect(requests[0]).toContain("account_id=");
    expect(requests[0]).not.toContain("start=");
    await shot(page, "R17.5-equity-all");

    // 近 1 月：必须带 start/end
    const monthResp = page.waitForResponse(
      (r) => r.url().includes("/settlements/equity-curve") && r.url().includes("start="),
    );
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "近 1 月" }).first().click();
    expect((await monthResp).ok()).toBeTruthy();
    const monthUrl = requests[requests.length - 1];
    expect(monthUrl).toMatch(/start=\d{4}-\d{2}-\d{2}/);
    expect(monthUrl).toMatch(/end=\d{4}-\d{2}-\d{2}/);
    await shot(page, "R17.5-equity-1m");

    // 近 3 月：区间起点变化
    const threeResp = page.waitForResponse(
      (r) => r.url().includes("/settlements/equity-curve") && r.url().includes("start="),
    );
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "近 3 月" }).first().click();
    expect((await threeResp).ok()).toBeTruthy();
    const threeUrl = requests[requests.length - 1];
    expect(threeUrl).not.toBe(monthUrl);

    // 自定义：出现 daterange 控件，填起止日期后发出带自定义区间的请求
    await page.getByTestId("settlements-range").click();
    await page.locator(".n-base-select-option").filter({ hasText: "自定义" }).first().click();
    await expect(page.locator(".n-date-picker").first()).toBeVisible();
    await shot(page, "R17.5-equity-custom-controls");

    const customResp = page.waitForResponse(
      (r) =>
        r.url().includes("/settlements/equity-curve") &&
        r.url().includes("start=") &&
        r.url().includes("end="),
    );
    const pickerInputs = page.locator(".n-date-picker input");
    await pickerInputs.nth(0).click();
    const panel = page.locator(".n-date-panel").last();
    await expect(panel).toBeVisible();
    const dayCells = panel.locator(".n-date-panel-date:not(.n-date-panel-date--excluded)");
    await dayCells.filter({ hasText: /^1$/ }).first().click();
    await dayCells.filter({ hasText: /^20$/ }).first().click();
    await expect(pickerInputs.nth(0)).toHaveValue(/\d{4}-\d{2}-\d{2}/);
    await expect(pickerInputs.nth(1)).toHaveValue(/\d{4}-\d{2}-\d{2}/);
    // Naive daterange 默认带“确认”动作，点击后提交自定义区间
    await page.getByRole("button", { name: "Confirm", exact: true }).last().click();
    expect((await customResp).ok()).toBeTruthy();
    const customUrl = requests[requests.length - 1];
    expect(customUrl).toMatch(/start=\d{4}-\d{2}-\d{2}/);
    expect(customUrl).toMatch(/end=\d{4}-\d{2}-\d{2}/);
    // 自定义区间与预设区间不同
    expect(customUrl).not.toBe(threeUrl);
    await shot(page, "R17.5-equity-custom-range");
  });

  test("R-17.4 结算记录明细展示对账/资金/持仓差异", async ({ page }) => {
    await page.goto("/settlements");
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    const rows = page.getByTestId("settlement-row");
    await expect(rows.first()).toBeVisible();
    const seeded = rows.filter({ hasText: "2026-01-15" });
    await expect(seeded.first()).toBeVisible();
    await seeded.first().click();
    await expect(page.getByText("对账通过").first()).toBeVisible();

    await page.getByText("结算详情（对账差异）").click();
    await expect(page.getByText("结算权益", { exact: true })).toBeVisible();
    await expect(page.getByText("本地持仓", { exact: true })).toBeVisible();
    await expect(page.getByText("结算持仓", { exact: true })).toBeVisible();
    // seed 记录 funds 已解析：摘要隐藏，资金数据只在「结算单资金状况」表格展示。
    await expect(page.getByText("结算单板块", { exact: true })).toBeVisible();
    const funds = page.getByTestId("settlement-section-funds");
    await expect(funds).toContainText("结算单资金状况");
    await expect(funds).toContainText("期末结存");
    await expect(funds).toContainText("1000000");
    await expect(page.getByTestId("settlement-reconcile-cash")).toHaveCount(0);
    await shot(page, "R17.4-record-detail");
  });

  test("R-17.6 手动导入真实 CSV 文件（识别/结果/记录刷新）", async ({ page }) => {
    await page.goto("/settlements");
    await page.getByTestId("settlements-import").click();
    const modal = page.getByTestId("settlements-import-modal");
    await expect(modal).toBeVisible();
    await expect(modal.getByTestId("settlements-import-account")).not.toHaveText("未激活交易账号");

    const csv =
      "合约,方向,持仓量,均价,权益,日期,来源\n" +
      "rb2701,LONG,1,3000,1000500.25,2026-01-20,broker\n";
    await modal
      .getByTestId("settlements-import-file-input")
      .setInputFiles({ name: "settlement_20260120.csv", mimeType: "text/csv", buffer: Buffer.from(csv) });
    await expect(modal.getByText(/已读取 \d+ 字符/)).toBeVisible();
    await shot(page, "R17.6-file-picked");

    const imported = page.waitForResponse(
      (r) => r.url().includes("/settlements/import-auto") && r.request().method() === "POST",
    );
    await modal.getByTestId("settlements-import-submit").click();
    const resp = await imported;
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as { imported: number; format: string };
    expect(body.imported).toBe(1);
    await expect(modal.getByTestId("settlements-import-result")).toContainText("导入 1 组");
    await expect(modal.getByTestId("settlements-import-result")).toContainText("1000500.25");
    await shot(page, "R17.6-import-result");
    await modal.getByRole("button", { name: "完成" }).click();

    // 导入后记录列表出现 2026-01-20
    await expect(page.getByTestId("settlement-row").filter({ hasText: "2026-01-20" })).toBeVisible();
    await shot(page, "R17.6-record-list");
  });
});

test.describe("U-09 数值精度（真实后端）", () => {
  test("保护单触发价/数量按字段精度展示，不透出 Decimal 尾部零", async ({ page }) => {
    await login(page);
    const accountId = await activateSeededAccount(page);
    // 后端仍按 Decimal scale 序列化（如 "1.00000000"/"1.0000"），前端负责按
    // tick_size / 整数手数格式化；这里只断言页面展示，不再要求 API 原始字符串。
    const resp = await page.request.get(`/api/protective-orders?account_id=${accountId}`);
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as {
      protective_orders: Array<{ contract: string; trigger_price: string; quantity: string }>;
    };
    expect(body.protective_orders.length, "seed 保护单存在").toBeGreaterThan(0);
    await openTradingDeskTab(page, "protective");
    const rows = page.getByTestId("protective-row");
    await expect(rows).toHaveCount(body.protective_orders.length);
    await shot(page, "U09-protective-precision");
    const prices = page.getByTestId("protective-trigger-price");
    const quantities = page.getByTestId("protective-quantity");
    await expect(prices).toHaveCount(body.protective_orders.length);
    await expect(quantities).toHaveCount(body.protective_orders.length);
    for (let i = 0; i < body.protective_orders.length; i += 1) {
      const raw = body.protective_orders[i];
      const priceText = (await prices.nth(i).innerText()).trim();
      const qtyText = (await quantities.nth(i).innerText()).trim();
      // 小数部分若存在，末位必须非零（"1.00000000" → "1"，"3500.00" → "3,500"）。
      expect(priceText, `${raw.contract} 触发价展示（API=${raw.trigger_price}）`).toMatch(
        /^\d[\d,]*(?:\.\d*[1-9])?$/,
      );
      expect(qtyText, `${raw.contract} 数量展示（API=${raw.quantity}）`).toMatch(/^\d[\d,]*$/);
    }
  });
});

test.describe("策略 F-22/F-25/F-53 + U-12/U-13/U-14（真实后端）", () => {
  test("列表中文文案 + 详情刷新 + 版本代码预览 + 删除策略", async ({ page }) => {
    await login(page);
    const name = `UI-IU 临时策略 ${Date.now()}`;
    // 模板已由 seed 占用（R-22 同模板唯一），这里用自定义 CODE 入口创建临时策略。
    const plan = {
      schema_version: 1,
      source: "custom_code",
      universe: { mode: "symbols", symbols: ["rb"] },
      timeframes: { execution: "1m", evaluation: ["15m"] },
      rules: [{ id: "demo", name: "演示规则", summary: "UI-IU", execution: { timeframe: "1m", mode: "next_open" } }],
    };
    const sourceCode = [
      "from futures_trading.strategy_sdk import Bar, CodeContext, Strategy",
      "",
      "class Demo(Strategy):",
      '    name = "demo"',
      '    supported_intervals = ("15m",)',
      "",
      "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:",
      "        pass",
      "",
    ].join("\n");
    const created = await page.request.post("/api/strategies", {
      data: {
        name,
        mode: "CODE",
        plan,
        source_code: sourceCode,
        code: { entrypoints: { demo: "Demo" } },
        universe: ["rb"],
      },
    });
    if (!created.ok()) {
      console.log("create strategy status", created.status(), await created.text());
    }
    expect(created.ok(), "创建临时策略").toBeTruthy();
    const createdBody = (await created.json()) as { strategy_id: string };
    const sid = createdBody.strategy_id;

    try {
      await page.goto("/strategies");
      const row = page.getByTestId("strategy-item").filter({ hasText: name });
      await expect(row).toBeVisible();
      // U-12 状态中文、U-14 类型中文（不暴露 USER/STOPPED）
      await expect(row).toContainText("已停止");
      await expect(row).toContainText("用户策略");
      await expect(row).not.toContainText("STOPPED");
      await shot(page, "U12-U14-list-labels");

      // F-22：进入详情后点“刷新”应重新请求详情
      const detailRequests: string[] = [];
      page.on("request", (req) => {
        if (new URL(req.url()).pathname === `/api/strategies/${sid}`) detailRequests.push(req.url());
      });
      await row.click();
      await expect(page).toHaveURL(new RegExp(`/strategies/${sid}`));
      await expect(page.getByTestId("strategy-kind")).toBeVisible();
      const before = detailRequests.length;
      const refreshResp = page.waitForResponse(
        (r) => new URL(r.url()).pathname === `/api/strategies/${sid}`,
      );
      await page.getByRole("button", { name: "刷新", exact: true }).click();
      expect((await refreshResp).ok()).toBeTruthy();
      await expect.poll(() => detailRequests.length).toBeGreaterThan(before);

      // F-25：版本“代码”只读预览（前端直接用详情内的版本快照，不打新接口）
      await page.getByTestId("version-code-preview").first().click();
      await expect(page.getByTestId("version-code-content")).toBeVisible();
      await expect(page.getByTestId("version-code-content")).toContainText("class Demo");
      await shot(page, "F25-version-code-preview");
      await page.getByRole("button", { name: "关闭" }).last().click();

      // F-53：删除策略（确认弹窗 → 回列表 → 列表不再出现）
      await page.getByRole("button", { name: "删除策略" }).click();
      const dialog = page.getByTestId("confirm-dialog");
      await expect(dialog).toBeVisible();
      await shot(page, "F53-delete-confirm");
      const deleted = page.waitForResponse(
        (r) => new URL(r.url()).pathname === `/api/strategies/${sid}` && r.request().method() === "DELETE",
      );
      await page.getByTestId("confirm-accept").click();
      expect((await deleted).ok()).toBeTruthy();
      await expect(page).toHaveURL(/\/strategies$/);
      await expect(page.getByTestId("strategy-item").filter({ hasText: name })).toHaveCount(0);
      await shot(page, "F53-deleted-list");
    } finally {
      // 兜底：测试失败时清理临时策略
      await page.request.delete(`/api/strategies/${sid}`).catch(() => undefined);
    }
  });
});
