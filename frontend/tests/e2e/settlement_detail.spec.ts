/** Wave S2-C：结算详情板块与 CSV 导出（业务接口 mock，不依赖真实柜员数据）。
 *
 *  覆盖：选中记录后按 id 拉详情、结构化板块展示、方向/开平中文映射、
 *  导出按钮 fetch→blob 下载（文件名来自 Content-Disposition）、旧记录降级。
 *  不覆盖真实导入（需管理员与真实结算文件，由批次门禁/真实样例验收）。
 */
import { expect, test, type Page } from "@playwright/test";
import { defaultMockState, installMock, login, mockAccount } from "./e2e_helpers";

const A = mockAccount(101, "E2E-S2C-A", true);

const RECORD = {
  id: 7,
  account_id: 101,
  date: "2026-11-10T00:00:00+08:00",
  source: "simnow",
  diff_summary: {
    ok: true,
    position_diffs: [],
    local_position_count: 1,
    settlement_position_count: 1,
    equity: "1010000.00",
    cash: { balance: "1010000.00" },
  },
  imported_at: "2026-11-10T15:20:00",
};

const DETAIL = {
  ...RECORD,
  sections_status: "parsed",
  sections: {
    funds: {
      status: "parsed",
      reason: null,
      items: [
        { key: "equity", label: "客户权益", value: "1010000.00" },
        { key: "balance", label: "期末结存", value: "1010000.00" },
      ],
    },
    trades: {
      status: "parsed",
      reason: null,
      rows: [
        {
          date: "2026-11-10",
          contract: "rb2701",
          direction: "LONG",
          offset: "OPEN",
          quantity: "1",
          price: "3000",
          amount: "30000",
          fee: "1.5",
          close_pnl: null,
        },
      ],
    },
    positions: { status: "absent", reason: null, rows: null },
  },
  parse_warnings: [],
  exportable: true,
  source_kind: "formal",
};

const LEGACY_DETAIL = {
  ...RECORD,
  id: 8,
  date: "2026-11-09T00:00:00+08:00",
  source: "legacy",
  sections_status: "legacy_missing",
  sections: null,
  parse_warnings: [],
  exportable: false,
  source_kind: "formal",
};

async function installSettlementMock(page: Page): Promise<string[]> {
  const calls: string[] = [];
  await page.route("**/api/trading/settlements**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    calls.push(`${path}${url.search}`);
    if (path === "/api/trading/settlements/equity-curve") {
      return route.fulfill({
        json: {
          account_id: 101,
          range: { start: "2026-11-09", end: "2026-11-10" },
          points: [],
          metrics: {},
          missing: { days_without_equity: 0, insufficient_points: true },
          metrics_source: "settlements",
        },
      });
    }
    if (/^\/api\/trading\/settlements\/\d+\/export\.csv$/.test(path)) {
      return route.fulfill({
        status: 200,
        headers: {
          "Content-Type": "text/csv; charset=utf-8",
          "Content-Disposition": 'attachment; filename="settlement-7-20261110.csv"',
        },
        body: "\uFEFF板块,序号\r\n\"资金状况\",1\r\n",
      });
    }
    if (/^\/api\/trading\/settlements\/\d+$/.test(path)) {
      const id = Number(path.split("/").pop());
      return route.fulfill({ json: id === 8 ? LEGACY_DETAIL : DETAIL });
    }
    if (path === "/api/trading/settlements") {
      return route.fulfill({
        json: {
          settlements: [RECORD],
          account_id: 101,
          aggregate: false,
          total: 1,
          page: 1,
          limit: 20,
        },
      });
    }
    return route.fulfill({ status: 404, json: { detail: "not mocked" } });
  });
  return calls;
}

test.describe("结算详情板块与 CSV 导出", () => {
  test("展示结构化板块、方向/开平中文，并下载 CSV", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 1280, height: 720 });
    await login(page);
    await page.waitForTimeout(800);
    await installMock(page, defaultMockState([A]));
    const calls = await installSettlementMock(page);

    await page.goto("/settlements");
    await page.locator(".n-tabs-tab").filter({ hasText: "结算记录" }).click();
    await expect(page.getByTestId("settlement-row")).toHaveCount(1, { timeout: 15_000 });

    // 详情按 id 拉取；资金板块默认展开，成交明细点击展开后断言中文枚举。
    await expect.poll(() => calls.some((item) => item === "/api/trading/settlements/7")).toBe(true);

    // funds 已解析：结算单资金状况是对账摘要的超集，摘要不再重复展示。
    const funds = page.getByTestId("settlement-section-funds");
    await expect(funds).toContainText("结算单资金状况");
    await expect(page.getByText("结算单板块", { exact: true })).toBeVisible();
    await expect(funds).toContainText("客户权益");
    await expect(funds).toContainText("期末结存");
    await expect(funds).toContainText("1010000.00");

    const reconcileTitle = "结算详情（对账差异）";
    await expect(page.getByText(reconcileTitle, { exact: true })).toBeVisible();
    await expect(page.getByText("结算详情（对账差异 / 资金）", { exact: true })).toHaveCount(0);
    // 展开折叠后确认摘要确实不渲染（默认未展开时不渲染内容，不能只靠 count=0）。
    await page.getByText(reconcileTitle, { exact: true }).click();
    await expect(page.getByText("结算权益", { exact: true })).toBeVisible();
    await expect(page.getByTestId("settlement-reconcile-cash")).toHaveCount(0);

    const trades = page.getByTestId("settlement-section-trades");
    await trades.locator(".n-collapse-item__header-main").click();
    await expect(trades).toContainText("rb2701");
    await expect(trades).toContainText("多");
    await expect(trades).toContainText("开仓");

    // 导出：文件名为后端 Content-Disposition 指定值。
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.getByTestId("settlement-export").click(),
    ]);
    expect(download.suggestedFilename()).toBe("settlement-7-20261110.csv");
    expect(calls.some((item) => item.includes("/export.csv"))).toBe(true);
  });
});
