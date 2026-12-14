/** E2E：回测详情成本披露。
 *
 *  隔离 lane（`bash scripts/agent/test.sh e2e tests/e2e/backtest_cost.spec.ts`）：
 *  真实登录 + 真实前端，`/api/backtest/**` 全部 `page.route` mock，不写库、不碰真实
 *  回测数据。覆盖：
 *  - 成本块只读 `config.cost`：profile 版本徽标、基准未校准/已校准、滑点口径、
 *    保证金峰值均带“元”；
 *  - 交易明细：手续费列可展开 fee_detail、滑点列、缺失字段显示“不适用”；无 fee_detail
 *    时明确“无逐笔明细（旧任务）”；
 *  - CSV：`slippage_cost` 只追加在末尾，旧列顺序不变；
 *  - 旧任务（无 config.cost）：显示“旧成本口径（未记录），不可横向比较”，不把缺字段当 0；
 *  - comparable=true、未知 slippage_mode 不回显英文、窄屏布局各一条用例。
 */
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import {
  costPayloadFixture as NEW_COST,
  costTradesFixture as NEW_TRADES,
  type CostPayload,
  type TradePayload,
} from "./backtest_cost_fixtures";
import { login } from "./e2e_helpers";

const NEW_RUN = "bt-cost-new";
const LEGACY_RUN = "bt-cost-legacy";
const PARTIAL_RUN = "bt-cost-partial";
const COMPARABLE_RUN = "bt-cost-comparable";
const UNKNOWN_SLIPPAGE_RUN = "bt-cost-unknown-slippage";
const ROLL_IN_RANGE_RUN = "bt-cost-roll-in-range";

const LEGACY_TRADES: TradePayload[] = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "3800",
    commission: "10.00",
    pnl: null,
    ts: "2025-01-10T09:05:00+08:00",
  },
];

const PARTIAL_TRADES: TradePayload[] = [
  {
    symbol: "rb",
    contract: "rb2701",
    direction: "LONG",
    offset: "OPEN",
    quantity: "1",
    price: "3800",
    commission: "3.00",
    pnl: null,
    ts: "2026-10-12T09:05:00+08:00",
    slippage_cost: null,
    fee_detail: null,
  },
];

/** 可比成本快照：comparable=true 且来源全为券商结算单。 */
const COMPARABLE_COST: CostPayload = {
  ...NEW_COST,
  profile_versions: [
    { symbol: "rb", version: 5, effective_from: "2026-10-01", source: "BROKER_SETTLEMENT" },
  ],
  margin_peak: "222222.00",
  comparable: true,
};

interface MockRun {
  run_id: string;
  status: string;
  universe: string[];
  /** config.cost。 */
  configCost?: CostPayload | null;
  /** 换月适用但区间内无事件：shortText 为 6 字「区间内无换月」。 */
  rollInRange?: boolean;
  trades: TradePayload[];
}

const RUNS: Record<string, MockRun> = {
  [NEW_RUN]: {
    run_id: NEW_RUN,
    status: "SUCCEEDED",
    universe: ["rb", "cu"],
    configCost: NEW_COST,
    trades: NEW_TRADES,
  },
  [LEGACY_RUN]: { run_id: LEGACY_RUN, status: "SUCCEEDED", universe: ["rb"], trades: LEGACY_TRADES },
  [PARTIAL_RUN]: {
    run_id: PARTIAL_RUN,
    status: "SUCCEEDED",
    universe: ["rb"],
    configCost: {
      ...NEW_COST,
      profile_versions: [],
      commission_mode: null,
      broker_per_lot_fee: null,
      commission_total: null,
      slippage_mode: null,
      slippage_total: null,
      roll_cost: null,
      margin_peak: null,
      margin_peak_utilization_pct: null,
      margin_insufficient_rejects: null,
    },
    trades: PARTIAL_TRADES,
  },
  [COMPARABLE_RUN]: {
    run_id: COMPARABLE_RUN,
    status: "SUCCEEDED",
    universe: ["rb"],
    configCost: COMPARABLE_COST,
    trades: NEW_TRADES.slice(0, 1),
  },
  [UNKNOWN_SLIPPAGE_RUN]: {
    run_id: UNKNOWN_SLIPPAGE_RUN,
    status: "SUCCEEDED",
    universe: ["rb"],
    configCost: { ...NEW_COST, slippage_mode: "LEGACY_TEST", slippage_total: "0.00" },
    trades: NEW_TRADES.slice(0, 1),
  },
  [ROLL_IN_RANGE_RUN]: {
    run_id: ROLL_IN_RANGE_RUN,
    status: "SUCCEEDED",
    universe: ["rb", "cu"],
    configCost: NEW_COST,
    rollInRange: true,
    trades: NEW_TRADES,
  },
};

function summary(run: MockRun): Record<string, unknown> {
  return {
    run_id: run.run_id,
    owner_id: 1,
    strategy_id: "USER_STRATEGY",
    strategy_name: "E2E 成本策略",
    param_version: 1,
    universe: run.universe,
    interval_minutes: 1440,
    status: run.status,
    progress: 100,
    retry_count: 0,
    error: null,
    created_at: "2026-10-12T08:00:00+08:00",
    start_date: "2026-10-01T09:00:00+08:00",
    end_date: "2026-10-12T15:00:00+08:00",
    started_at: "2026-10-12T08:00:00+08:00",
    finished_at: "2026-10-12T08:01:00+08:00",
  };
}

function report(run: MockRun): Record<string, unknown> {
  const config: Record<string, unknown> = {
    strategy_name: "E2E 成本策略",
    signal_intervals: ["day"],
    execution_interval: "1m",
    roll_count: 1,
    roll_verified: 1,
    roll_unverified: 0,
    roll_tqsdk: 0,
    roll_mapping_exceptions: 0,
    roll_adjust: "difference",
    roll_events: [],
  };
  if (run.configCost) config.cost = run.configCost;
  if (run.rollInRange) {
    config.roll_applicable = true;
    config.roll_status = "APPLIED";
    config.roll_reason = "NO_EVENT_IN_RANGE";
  }
  return {
    run_id: run.run_id,
    config,
    metrics: {
      total_return_pct: "12.5",
      max_drawdown_pct: "3.2",
      sharpe: "1.1",
      win_rate_pct: "55",
      trade_count: String(run.trades.length),
    },
    signal_stats: {},
    equity_points: 0,
    trade_count: run.trades.length,
    created_at: "2026-10-12T08:01:00+08:00",
  };
}

async function installBacktestMock(page: Page): Promise<void> {
  await page.route("**/api/backtest/**", async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (request.method() !== "GET") return route.fulfill({ status: 404, json: { detail: "mock" } });

    if (path === "/api/backtest/runs") {
      return route.fulfill({ json: { runs: Object.values(RUNS).map(summary) } });
    }
    const equityMatch = /^\/api\/backtest\/runs\/([^/]+)\/equity$/.exec(path);
    if (equityMatch) {
      return route.fulfill({ json: { run_id: equityMatch[1], points: [] } });
    }
    const tradesMatch = /^\/api\/backtest\/runs\/([^/]+)\/trades$/.exec(path);
    if (tradesMatch) {
      const run = RUNS[tradesMatch[1]];
      if (!run) return route.fulfill({ status: 404, json: { detail: "not found" } });
      return route.fulfill({ json: { run_id: run.run_id, total: run.trades.length, trades: run.trades } });
    }
    const reportMatch = /^\/api\/backtest\/reports\/([^/]+)$/.exec(path);
    if (reportMatch) {
      const run = RUNS[reportMatch[1]];
      if (!run) return route.fulfill({ status: 404, json: { detail: "not found" } });
      return route.fulfill({
        json: { run_id: run.run_id, status: run.status, error: null, report: report(run), trades: run.trades },
      });
    }
    const runMatch = /^\/api\/backtest\/runs\/([^/]+)$/.exec(path);
    if (runMatch) {
      const run = RUNS[runMatch[1]];
      if (!run) return route.fulfill({ status: 404, json: { detail: "not found" } });
      return route.fulfill({ json: summary(run) });
    }
    return route.fulfill({ status: 404, json: { detail: "mock" } });
  });
}

/** 元素右缘距容器 border-box 右缘的像素差；任一不可见时返回负无穷以便断言失败。 */
async function rightGap(inner: Locator, outer: Locator): Promise<number> {
  const [innerBox, outerBox] = await Promise.all([inner.boundingBox(), outer.boundingBox()]);
  if (!innerBox || !outerBox) return Number.NEGATIVE_INFINITY;
  return outerBox.x + outerBox.width - (innerBox.x + innerBox.width);
}

/** 页面级水平溢出像素（>0 = 页面横滚）。 */
async function pageHorizontalOverflow(page: Page): Promise<number> {
  return page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
}

/** 元素按行分组后的高度，用于校验同一 grid 行内卡片等高。 */
async function rowHeights(locator: Locator): Promise<Map<number, number[]>> {
  const boxes = await locator.evaluateAll((els) =>
    els.map((el) => {
      const rect = el.getBoundingClientRect();
      return { top: Math.round(rect.top), height: Math.round(rect.height) };
    }),
  );
  const rows = new Map<number, number[]>();
  for (const { top, height } of boxes) rows.set(top, [...(rows.get(top) ?? []), height]);
  return rows;
}

/** 拦截 Blob 生成，读取导出的文件文本；不改页面导出实现。 */async function captureNextBlobText(
  page: Page,
  marker = "slippage_cost",
): Promise<() => Promise<string>> {
  await page.evaluate(() => {
    const store = window as unknown as { __blobText: string | null };
    store.__blobText = null;
    const original = URL.createObjectURL.bind(URL);
    URL.createObjectURL = (blob: Blob) => {
      void blob.text().then((text) => {
        store.__blobText = text;
      });
      return original(blob);
    };
  });
  return async () => {
    await expect
      .poll(() => page.evaluate(() => (window as unknown as { __blobText: string | null }).__blobText ?? ""))
      .toContain(marker);
    return page.evaluate(() => (window as unknown as { __blobText: string | null }).__blobText ?? "");
  };
}

test.describe("回测成本披露", () => {
  test.beforeEach(async ({ page }) => {
    await login(page);
    await installBacktestMock(page);
  });

  test("新任务：成本块来源/滑点/保证金与手续费明细一致，CSV 末尾追加滑点", async ({ page }) => {
    await page.goto(`/backtest/${NEW_RUN}`);
    await expect(page.getByTestId("backtest-detail-card")).toBeVisible();
    // R-11.12：旧报告仅有 roll_count 时显示次数并标注历史未记录适用性。
    await expect(page.getByTestId("backtest-meta-execution")).toContainText("1m");
    await expect(page.getByTestId("backtest-meta-signals")).toContainText("day");
    await expect(page.getByTestId("backtest-meta-rolls")).toContainText("1（历史任务未记录适用性）");

    const block = page.getByTestId("backtest-cost-block");
    await expect(block).toContainText("成本");
    const profiles = block.getByTestId("backtest-cost-profile");
    await expect(profiles).toHaveCount(2);
    await expect(profiles.nth(0)).toContainText("rb v3 · 已校准");
    await expect(profiles.nth(0)).toHaveAttribute("data-source", "BROKER_SETTLEMENT");
    await expect(profiles.nth(1)).toContainText("cu v2 · 基准未校准");
    await expect(profiles.nth(1)).toHaveAttribute("data-source", "EXCHANGE_DEFAULT");

    // 来源 tooltip 只显示中文译名，不回显枚举。
    await profiles.nth(0).hover();
    const sourceTip = page.locator(".n-popover").filter({ hasText: "生效日" }).first();
    await expect(sourceTip).toContainText("券商结算单");
    await expect(sourceTip).not.toContainText("BROKER_SETTLEMENT");

    await expect(block.getByTestId("backtest-cost-commission")).toContainText("12,345.6 元");
    await expect(block.getByTestId("backtest-cost-slippage")).toContainText("无滑点 · 0 元");
    await expect(block.getByTestId("backtest-cost-roll")).toContainText("240 元");
    await expect(block.getByTestId("backtest-cost-margin-peak")).toContainText("180,000 元");
    await expect(block.getByTestId("backtest-cost-margin-util")).toContainText("62.5%");
    await expect(block.getByTestId("backtest-cost-margin-rejects")).toContainText("2");
    await expect(block.getByTestId("backtest-cost-note")).toContainText("每手加收 0.01 元/手");
    await expect(block.getByTestId("backtest-cost-calibration")).toContainText("基准未校准");

    // 滑点列：有值显示金额，缺字段显示“不适用”。
    const slippageCells = page.getByTestId("backtest-trade-slippage");
    await expect(slippageCells).toHaveCount(3);
    await expect(slippageCells.nth(0)).toHaveText("5");
    await expect(slippageCells.nth(1)).toHaveText("0");
    await expect(slippageCells.nth(2)).toHaveText("不适用");

    // 手续费列可展开：点击不切到 K 线 Tab，明细含模式/交易所标准/每手加收/今昨桶/最低费。
    const feeToggles = page.getByTestId("backtest-trade-fee-toggle");
    await expect(feeToggles).toHaveCount(2);
    await feeToggles.nth(1).click();
    const feeDetail = page.getByTestId("backtest-trade-fee-detail");
    await expect(feeDetail).toBeVisible();
    await expect(feeDetail).toContainText("计费模式");
    await expect(feeDetail).toContainText("按手 + 按额");
    await expect(feeDetail).toContainText("交易所标准");
    await expect(feeDetail).toContainText("8");
    await expect(feeDetail).toContainText("0.01 元/手");
    await expect(feeDetail).toContainText("平今");
    await expect(feeDetail).toContainText("5 元（已触发）");
    await expect(page.getByTestId("backtest-trade-row")).toHaveCount(3);
    // 无 fee_detail 的成交：手续费不可展开并明确“无逐笔明细（旧任务）”。
    const missingFee = page.getByTestId("backtest-trade-fee-missing");
    await expect(missingFee).toHaveCount(1);
    await expect(missingFee).toContainText("无明细");
    await expect(missingFee).toHaveAttribute("title", /无逐笔明细（旧任务）/);
    await expect(page.getByText("无 ▾ 为旧任务/无逐笔明细")).toBeVisible();
    await feeToggles.nth(1).click();
    await expect(page.getByTestId("backtest-trade-fee-detail")).toHaveCount(0);

    // CSV：slippage_cost 追加在末尾，旧列顺序不变。
    const readCsv = await captureNextBlobText(page);
    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "导出 CSV" }).click();
    await downloadPromise;
    const csv = (await readCsv()).replace(/^\uFEFF/, "");
    const lines = csv.split("\n");
    expect(lines[0]).toBe(
      "ts,symbol,contract,direction,offset,quantity,price,commission,pnl,slippage_cost",
    );
    expect(lines[1].split(",").slice(0, 9)).toEqual([
      '"2026-10-10T09:05:00+08:00"',
      '"rb"',
      '"rb2701"',
      '"LONG"',
      '"OPEN"',
      '"2"',
      '"3800"',
      '"12.34"',
      '""',
    ]);
    expect(lines[1].endsWith('"5.00"')).toBe(true);
    expect(lines[3].endsWith('""')).toBe(true);

    // 报告 JSON 导出沿用页面已有实现，必须携带 config.cost。
    const readJson = await captureNextBlobText(page, "commission_total");
    const jsonDownload = page.waitForEvent("download");
    await page.getByRole("button", { name: "导出 JSON" }).click();
    await jsonDownload;
    const exported = JSON.parse(await readJson()) as {
      report: { config: { cost: { margin_peak: string; profile_versions: unknown[] } } };
    };
    expect(exported.report.config.cost.margin_peak).toBe("180000.00");
    expect(exported.report.config.cost.profile_versions).toHaveLength(2);
  });

  test("旧任务与缺失字段：旧成本口径/不适用，不把缺失值显示成 0", async ({ page }) => {
    await page.goto(`/backtest/${LEGACY_RUN}`);
    await expect(page.getByTestId("backtest-detail-card")).toBeVisible();
    await expect(page.getByTestId("backtest-cost-legacy")).toContainText("旧成本口径（未记录）");
    await expect(page.getByTestId("backtest-cost-legacy")).toContainText("不可横向比较");
    await expect(page.getByTestId("backtest-cost-profile")).toHaveCount(0);

    await page.goto(`/backtest/${PARTIAL_RUN}`);
    const block = page.getByTestId("backtest-cost-block");
    await expect(block.getByTestId("backtest-cost-profiles-empty")).toHaveText("版本未记录");
    for (const id of [
      "backtest-cost-commission",
      "backtest-cost-roll",
      "backtest-cost-margin-peak",
      "backtest-cost-margin-util",
      "backtest-cost-margin-rejects",
    ]) {
      await expect(block.getByTestId(id)).toContainText("不适用");
    }
    await expect(block.getByTestId("backtest-cost-slippage")).toContainText("不适用");
    await expect(block.getByTestId("backtest-cost-slippage")).not.toContainText("0");

    // 无 fee_detail 的成交不可展开；slippage_cost 缺失显示“不适用”。
    await expect(page.getByTestId("backtest-trade-fee-toggle")).toHaveCount(0);
    await expect(page.getByTestId("backtest-trade-fee-missing")).toHaveCount(1);
    await expect(page.getByTestId("backtest-trade-slippage").first()).toHaveText("不适用");
  });

  test("comparable=true：config.cost 已校准可对照；窄屏仍完整展示", async ({ page }) => {
    await page.setViewportSize({ width: 900, height: 900 });
    await page.goto(`/backtest/${COMPARABLE_RUN}`);
    const block = page.getByTestId("backtest-cost-block");
    await expect(block).toBeVisible();

    await expect(block.getByTestId("backtest-cost-margin-peak")).toContainText("222,222 元");
    await expect(block.getByTestId("backtest-cost-calibration")).toContainText("已校准");
    await expect(block.getByTestId("backtest-cost-calibration")).toContainText("可用于实盘对照");
    await expect(block.getByTestId("backtest-cost-profile")).toHaveCount(1);
    await expect(block.getByTestId("backtest-cost-profile")).toContainText("rb v5 · 已校准");

    // 窄屏下 6 个成本项仍在，网格回落 3 列。
    await expect(block.locator(".cost-item")).toHaveCount(6);
    await expect(block.locator(".cost-item").first()).toBeVisible();
  });

  test("未知滑点口径：显示“口径未记录”，不回显英文枚举", async ({ page }) => {
    await page.goto(`/backtest/${UNKNOWN_SLIPPAGE_RUN}`);
    const slippage = page.getByTestId("backtest-cost-slippage");
    await expect(slippage).toContainText("口径未记录");
    await expect(slippage).toContainText("0 元");
    await expect(slippage).not.toContainText("LEGACY_TEST");
  });

  test("换月 6 字文案：1440/1100/760 文本态不越界、卡片等高、页面不横滚", async ({ page }) => {
    await page.goto(`/backtest/${ROLL_IN_RANGE_RUN}`);
    const value = page.getByTestId("backtest-metric-roll-value");
    const card = page.getByTestId("backtest-metric-roll");
    await expect(value).toHaveText("区间内无换月");
    // 6 字也必须进入文本态（14px、可换行），不再用 24px nowrap 撑破卡片。
    await expect(value).toHaveClass(/metric-value-text/);

    for (const width of [1440, 1100, 760]) {
      await page.setViewportSize({ width, height: 900 });
      // 换月值右缘距卡片 border-box 右缘 ≥8px，0px 越界即失败。
      await expect.poll(() => rightGap(value, card)).toBeGreaterThanOrEqual(8);
      // 同一 grid 行内卡片等高（文本换行不得让单卡独立变高）。
      for (const heights of (await rowHeights(page.locator(".metrics .metric"))).values()) {
        expect(new Set(heights).size).toBe(1);
      }
      expect(await pageHorizontalOverflow(page)).toBeLessThanOrEqual(0);
    }
  });

  test("交易明细：1440 九列全可见、末列完整；窄屏仅表格容器横滚", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(`/backtest/${NEW_RUN}`);
    const table = page.getByTestId("backtest-trade-table");
    const pnl = page.getByTestId("backtest-trade-pnl");
    await expect(page.getByTestId("backtest-trade-row")).toHaveCount(3);
    await expect(pnl).toHaveCount(3);

    // 1440：表格容器本身不横滚，末列「盈亏」右缘在容器内。
    const overflow1440 = await table.evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(overflow1440).toBeLessThanOrEqual(0);
    await expect.poll(() => rightGap(pnl.first(), table)).toBeGreaterThanOrEqual(0);
    expect(await pageHorizontalOverflow(page)).toBeLessThanOrEqual(0);
    // 9 列内容不横向溢出自己的单元格（时间列放得下完整日期时间）。
    const overflowingCells = await page
      .getByTestId("backtest-trade-row")
      .first()
      .evaluate((row) =>
        Array.from(row.children)
          .map((el) => ({
            text: (el.textContent ?? "").trim(),
            overflow: el.scrollWidth - el.clientWidth,
          }))
          .filter((item) => item.overflow > 0),
      );
    expect(overflowingCells).toEqual([]);

    // 760/900/1100：允许表格容器横滚，但页面不得横滚。
    for (const width of [1100, 900, 760]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await pageHorizontalOverflow(page)).toBeLessThanOrEqual(0);
      const box = await table.evaluate((el) => ({
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
      }));
      expect(box.clientWidth).toBeGreaterThan(0);
      expect(box.scrollWidth).toBeGreaterThanOrEqual(box.clientWidth);
    }
  });
});
