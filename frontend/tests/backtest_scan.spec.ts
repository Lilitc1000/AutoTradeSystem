/** 参数扫描表单与入口权限。
 *
 *  覆盖：
 *  - admin 才能看到扫描入口；普通用户不渲染；
 *  - 扫描中可取消等待（U-07）；
 *  - 扫描表单：无 JSON textarea、品种分组多选（全选/清空/至少 1 个）、结构化网格行、
 *    可选起止日期，提交请求带 start_date/end_date；
 *  - 信号周期多选 + 单执行周期；慢执行只提示不阻断；空选择/候选超限在请求前中文阻断；
 *  - 配置/结果两视图：提交后结果置顶，可返回配置重新扫描；
 *  - 结果展示 pending 统计中文标签；快执行整组“不适用”，旧响应缺失显示“未记录”而非 0；
 *  - 网格值只接受逗号/空格分隔的正整数，JSON 文本/非法组合在请求前被拦截。
 *
 *  真实权限与扫描执行由后端/E2E 覆盖；这里只验证前端表单与请求载荷。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NDatePicker, NInput, NSelect } from "naive-ui";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import { SCAN_STRATEGY_ID, scanStrategyDetail } from "./helpers/backtest_scan";
import {
  DEFAULT_ROLL_ADJUST,
  MAX_SCAN_CANDIDATES,
  ROLL_ADJUST_OPTIONS,
  buildCandidatePreview,
  buildScanGrid,
  buildScanPayload,
  isSlowExecution,
  normalizeRollAdjust,
  normalizeSignalIntervals,
  parseScanValues,
  pendingStatEntries,
  pendingStatRows,
  rollAdjustLabel,
  slowExecutionNotice,
  validateScanGridValues,
  validateScanIntervals,
  type ScanPayloadInput,
} from "../src/features/backtest";
import BacktestView from "../src/features/backtest/BacktestView.vue";
import { jsonResponse } from "./helpers/http";
import { createTestPinia, mountWithProviders } from "./helpers/mount";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** 模拟“扫描仍在计算”：只由 AbortSignal 中断。 */
function hangingFetch(init?: RequestInit): Promise<Response> {
  return new Promise((_resolve, reject) => {
    const signal = init?.signal;
    if (!signal) return;
    const abort = () => reject(new DOMException("Aborted", "AbortError"));
    if (signal.aborted) abort();
    else signal.addEventListener("abort", abort, { once: true });
  });
}

const INSTRUMENTS = {
  instruments: [
    { symbol: "rb", name: "螺纹钢", exchange: "SHFE", liquidity_tier: "HIGH" },
    { symbol: "ag", name: "白银", exchange: "SHFE", liquidity_tier: "HIGH" },
    { symbol: "jm", name: "焦煤", exchange: "DCE", liquidity_tier: "LOW" },
  ],
};

const RUN: BacktestRunSummary = {
  run_id: "run-1",
  owner_id: 1,
  strategy_id: SCAN_STRATEGY_ID,
  strategy_name: "默认趋势策略",
  param_version: 1,
  universe: ["rb"],
  interval_minutes: 1440,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-11-13T02:00:00",
  start_date: null,
  end_date: null,
  started_at: "2026-11-13T02:00:00",
  finished_at: "2026-11-13T02:05:00",
};

const REPORT: BacktestReport = {
  run_id: "run-1",
  config: { strategy_type: "USER" },
  metrics: {},
  signal_stats: {},
};

const SCAN_RESPONSE = {
  signal_intervals: ["day"],
  execution_interval: "day",
  grid: { fast_window: ["5", "10", "20"] },
  candidate_count: 3,
  evaluated_count: 3,
  partial: false,
  results: [
    {
      candidate_index: 0,
      signal_interval: "day",
      execution_interval: "day",
      params: { fast_window: "5", slow_window: "30", atr_window: "20" },
      total_return_pct: "1.2345",
      max_drawdown_pct: "-2.3456",
      sharpe: "0.9876",
      round_trips: 12,
      pending_stats: {
        created: 0,
        pending: 0,
        confirmed: 0,
        filled: 0,
        executed: 0,
        invalidated: 0,
        expired: 0,
        superseded: 0,
        cancelled_reverse: 0,
        cancelled_roll: 0,
        risk_rejected: 0,
        rejected: 0,
        skipped: 0,
        cancelled: 0,
        replaced: 0,
      },
    },
  ],
  failures: [],
  pending_stats: {
    created: 0,
    pending: 0,
    confirmed: 0,
    filled: 0,
    executed: 0,
    invalidated: 0,
    expired: 0,
    superseded: 0,
    cancelled_reverse: 0,
    cancelled_roll: 0,
    risk_rejected: 0,
    rejected: 0,
    skipped: 0,
    cancelled: 0,
    replaced: 0,
  },
};

interface FetchCall {
  url: string;
  method: string;
  body: unknown;
}

let calls: FetchCall[] = [];
let wrappers: ReturnType<typeof mount>[] = [];

interface MountOptions {
  /** 参数扫描请求实现（默认立即返回空结果）；测试用于模拟长请求挂起。 */
  scan?: (init?: RequestInit) => Promise<Response>;
  /** 覆盖详情/报告 fixture（用于验证旧内置任务与 IR 不可扫描）。 */
  run?: BacktestRunSummary;
  report?: BacktestReport;
  /** 策略详情响应；缺省返回 CODE 版本，missing 模拟旧 TREND_ATR 已无 DB 行。 */
  strategyDetail?: "ok" | "missing";
}

async function mountBacktestScan(role: "admin" | "user", options: MountOptions = {}) {
  calls = [];
  const pinia = createTestPinia();
  const activeRun = options.run ?? RUN;
  const activeReport = options.report ?? REPORT;

  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      calls.push({
        url,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
      if (url.includes("/api/users")) return Promise.resolve(jsonResponse({ users: [] }));
      if (url.includes("/api/strategies/")) {
        return options.strategyDetail === "missing"
          ? Promise.resolve(jsonResponse({ detail: "策略不存在" }, 404))
          : Promise.resolve(jsonResponse(scanStrategyDetail()));
      }
      if (url.includes("/api/market/instruments")) return Promise.resolve(jsonResponse(INSTRUMENTS));
      if (url.includes("/api/backtest/scan")) {
        return options.scan
          ? options.scan(init)
          : Promise.resolve(jsonResponse(SCAN_RESPONSE));
      }
      if (url.includes("/reports/")) {
        return Promise.resolve(jsonResponse({ run_id: "run-1", status: "SUCCEEDED", error: null, report: activeReport, trades: [] }));
      }
      if (url.includes("/trades")) return Promise.resolve(jsonResponse({ run_id: "run-1", total: 0, trades: [] }));
      if (url.includes("/equity")) return Promise.resolve(jsonResponse({ run_id: "run-1", points: [] }));
      if (url.includes("/api/backtest/runs/")) return Promise.resolve(jsonResponse(activeRun));
      if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [activeRun] }));
      return Promise.resolve(jsonResponse({}));
    }),
  );

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/backtest", component: { template: "<div />" } }],
  });
  await router.push("/backtest");
  const wrapper = mountWithProviders(BacktestView, {
    pinia,
    user: { id: 1, username: "e2e", role },
    props: { "run-id": "run-1" },
    global: { plugins: [router] },
  });
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();
  await flushPromises();

  // run-id 由路由 props 注入（/backtest/:runId），详情与扫描入口直接渲染。
  return wrapper;
}

async function openScan(wrapper: ReturnType<typeof mount>): Promise<void> {
  await wrapper.get('[data-testid="backtest-scan"]').trigger("click");
  await flushPromises();
  await flushPromises();
}

function scanPost(): FetchCall | undefined {
  return calls.find((call) => call.method === "POST" && call.url.includes("/api/backtest/scan"));
}

function clickTestId(testId: string): void {
  const button = document.querySelector<HTMLButtonElement>(`[data-testid="${testId}"]`);
  expect(button).not.toBeNull();
  button!.click();
}

function datePicker(wrapper: ReturnType<typeof mount>, testId: string) {
  return wrapper
    .findAllComponents(NDatePicker)
    .find((item) => item.attributes("data-testid") === testId)!;
}

function inputByTestId(wrapper: ReturnType<typeof mount>, testId: string) {
  return wrapper
    .findAllComponents(NInput)
    .find((item) => item.attributes("data-testid") === testId)!;
}

function modalText(): string {
  return document.querySelector('[data-testid="backtest-scan-modal"]')?.textContent ?? "";
}

function toggleSignalCheckbox(interval: string): void {
  const el = document.querySelector<HTMLElement>(`[data-testid="backtest-scan-signal-${interval}"]`);
  expect(el).not.toBeNull();
  const input = el!.querySelector<HTMLInputElement>("input");
  (input ?? el!).click();
}

function selectByTestId(wrapper: ReturnType<typeof mount>, testId: string) {
  const select = wrapper
    .findAllComponents(NSelect)
    .find((item) => item.attributes("data-testid") === testId);
  expect(select).toBeDefined();
  return select!;
}

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("BacktestView 参数扫描入口（F-28）", () => {
  it("admin 选中 CODE 策略任务时显示参数扫描按钮", async () => {
    const wrapper = await mountBacktestScan("admin");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(true);
  });

  it("旧内置 TREND_ATR 历史任务只读展示，不显示扫描按钮", async () => {
    const wrapper = await mountBacktestScan("admin", {
      run: { ...RUN, strategy_id: "TREND_ATR", strategy_name: null },
      report: {
        run_id: "run-1",
        config: { strategy_type: "TREND_ATR" },
        metrics: {},
        signal_stats: {},
      },
      strategyDetail: "missing",
    });
    // 报告仍正常渲染（导出入口存在），但执行入口不再出现。
    expect(wrapper.text()).toContain("导出 JSON");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(false);
  });

  it("IR 任务不显示扫描按钮，也不再请求策略详情", async () => {
    const wrapper = await mountBacktestScan("admin", {
      report: {
        run_id: "run-1",
        config: { strategy_type: "USER", kind: "IR" },
        metrics: {},
        signal_stats: {},
      },
    });
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(false);
    expect(calls.some((call) => call.url.includes("/api/strategies/"))).toBe(false);
  });

  it("普通用户选中同一任务时不渲染扫描按钮，也不显示 admin 范围筛选", async () => {
    const wrapper = await mountBacktestScan("user");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="backtest-scope"]').exists()).toBe(false);
  });

  it("扫描中可取消等待：中断长请求并退出 loading（U-07）", async () => {
    const signals: AbortSignal[] = [];
    const wrapper = await mountBacktestScan("admin", {
      scan: (init) => {
        if (init?.signal) signals.push(init.signal);
        return hangingFetch(init);
      },
    });

    await openScan(wrapper);

    const submit = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-submit"]');
    expect(submit).not.toBeNull();
    submit!.click();
    await flushPromises();
    await flushPromises();

    const cancel = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-cancel"]');
    expect(cancel).not.toBeNull();
    cancel!.click();
    await flushPromises();
    await flushPromises();

    expect(signals[0]?.aborted).toBe(true);
    expect(document.querySelector('[data-testid="backtest-scan-cancel"]')).toBeNull();
    // 取消不是失败：不把取消误渲染成扫描失败。
    expect(document.querySelector(".page-alert")).toBeNull();
  });
});

describe("参数扫描表单（R-11.7/11.8/11.9）", () => {
  it("弹窗没有 JSON 文本域，品种用分组多选并支持全选/清空", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-modal"]')).not.toBeNull();
    expect(document.querySelectorAll('[data-testid="backtest-scan-modal"] textarea').length).toBe(0);
    expect(document.querySelector('[data-testid="backtest-scan-instruments"]')).not.toBeNull();
    // 多信号周期（checkbox）+ 单执行周期（单选）都是真实控件，执行周期真实参与成交。
    expect(document.querySelector('[data-testid="backtest-scan-signal-intervals"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-execution-interval"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-signal-day"]')).not.toBeNull();
    expect(modalText()).toContain("已选 1 个");

    clickTestId("backtest-scan-symbols-clear");
    await flushPromises();
    expect(modalText()).toContain("已选 0 个");

    clickTestId("backtest-scan-symbols-all");
    await flushPromises();
    expect(modalText()).toContain("已选 3 个");

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();
    expect(scanPost()?.body).toMatchObject({ symbols: ["rb", "ag", "jm"] });
  });

  it("至少选择 1 个品种才允许提交", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    clickTestId("backtest-scan-symbols-clear");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-error"]')?.textContent).toContain(
      "请至少选择一个品种",
    );
    expect(scanPost()).toBeUndefined();
  });

  it("扫描网格是结构化行：默认一行、可添加第二行、可删除", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    expect(document.querySelectorAll('[data-testid="backtest-scan-grid-row"]').length).toBe(1);
    const removeFirst = document.querySelector<HTMLButtonElement>(
      '[data-testid="backtest-scan-grid-remove-0"]',
    );
    expect(removeFirst?.disabled).toBe(true);

    clickTestId("backtest-scan-grid-add");
    await flushPromises();
    expect(document.querySelectorAll('[data-testid="backtest-scan-grid-row"]').length).toBe(2);
    expect(document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-grid-add"]')?.disabled).toBe(true);

    clickTestId("backtest-scan-grid-remove-0");
    await flushPromises();
    expect(document.querySelectorAll('[data-testid="backtest-scan-grid-row"]').length).toBe(1);
  });

  it("网格值输入拒绝 JSON 文本，合法逗号列表可提交为数字数组", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    inputByTestId(wrapper, "backtest-scan-grid-values-0").vm.$emit("update:value", "[5, 10]");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    expect(document.querySelector('[data-testid="backtest-scan-error"]')?.textContent).toContain(
      "不支持 JSON 文本",
    );
    expect(scanPost()).toBeUndefined();

    inputByTestId(wrapper, "backtest-scan-grid-values-0").vm.$emit("update:value", "5, 10，15");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();
    expect((scanPost()?.body as { grid: Record<string, number[]> }).grid).toEqual({
      fast_window: [5, 10, 15],
    });
  });

  it("选择起止日期后提交，请求携带 start_date/end_date（YYYY-MM-DD）", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    datePicker(wrapper, "backtest-scan-start-date").vm.$emit(
      "update:formatted-value",
      "2026-01-01",
    );
    datePicker(wrapper, "backtest-scan-end-date").vm.$emit(
      "update:formatted-value",
      "2026-03-31",
    );
    await flushPromises();
    expect(document.querySelector('[data-testid="backtest-scan-date-error"]')).toBeNull();

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    expect(scanPost()?.body).toMatchObject({
      symbols: ["rb"],
      signal_intervals: ["day"],
      execution_interval: "day",
      params: { fast_window: 10, slow_window: 30, atr_window: 20 },
      start_date: "2026-01-01",
      end_date: "2026-03-31",
      grid: { fast_window: [5, 10, 20] },
      strategy_id: SCAN_STRATEGY_ID,
      strategy_version: 1,
    });
    // 旧单值 interval 已删除，不保留双路径。
    expect(scanPost()?.body).not.toHaveProperty("interval");
  });

  it("网格快线值 >= 慢线值时中文提示且不发请求", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    // 默认慢线窗口 30；把快线网格改为 30 即构成非法组合。
    inputByTestId(wrapper, "backtest-scan-grid-values-0").vm.$emit("update:value", "30");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-error"]')?.textContent).toContain(
      "必须小于慢线窗口",
    );
    expect(scanPost()).toBeUndefined();
  });

  it("多信号周期 + 单执行周期：候选实时展示，请求含两字段且无旧 interval", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    // 默认 day 信号/执行；追加 15m 后候选 = 2 信号 × 3 网格值 = 6 组。
    toggleSignalCheckbox("15m");
    await flushPromises();
    expect(document.querySelector('[data-testid="backtest-scan-candidate-count"]')?.textContent).toContain(
      "候选 6 组",
    );
    expect(document.querySelector('[data-testid="backtest-scan-candidate-preview"]')?.textContent).toContain(
      "15m · fast_window=5",
    );

    selectByTestId(wrapper, "backtest-scan-execution-interval").vm.$emit("update:value", "5m");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const body = scanPost()?.body as {
      signal_intervals: string[];
      execution_interval: string;
      interval?: string;
    };
    // 后端按分钟升序规范化；前端请求与候选顺序一致。
    expect(body.signal_intervals).toEqual(["15m", "day"]);
    expect(body.execution_interval).toBe("5m");
    expect(body).not.toHaveProperty("interval");
    expect(document.querySelector('[data-testid="backtest-scan-result-row"]')?.textContent).toContain(
      "day → day",
    );
  });

  it("复权方式默认 ratio：展示当前值，提交载荷带 roll_adjust", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    const select = selectByTestId(wrapper, "backtest-scan-roll-adjust");
    expect(select.props("value")).toBe("ratio");
    expect(
      document.querySelector('[data-testid="backtest-scan-roll-adjust-current"]')?.textContent,
    ).toContain("比例复权");

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();
    expect(scanPost()?.body).toMatchObject({ roll_adjust: "ratio" });
  });

  it("改选 difference 后载荷跟随，重新打开弹窗重置回 ratio", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    selectByTestId(wrapper, "backtest-scan-roll-adjust").vm.$emit("update:value", "difference");
    await flushPromises();
    expect(
      document.querySelector('[data-testid="backtest-scan-roll-adjust-current"]')?.textContent,
    ).toContain("价差复权");

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();
    expect(scanPost()?.body).toMatchObject({ roll_adjust: "difference" });

    clickTestId("backtest-scan-close");
    await flushPromises();
    calls = [];
    await openScan(wrapper);
    expect(selectByTestId(wrapper, "backtest-scan-roll-adjust").props("value")).toBe("ratio");
    expect(
      document.querySelector('[data-testid="backtest-scan-roll-adjust-current"]')?.textContent,
    ).toContain("比例复权");
  });

  it("慢执行不再阻断：显示等待/重确认提示，请求正常发出", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    // 默认执行 day；加入 15m 信号后，执行 day 慢于 15m，但慢执行合法。
    toggleSignalCheckbox("15m");
    await flushPromises();

    const notice = document.querySelector(
      '[data-testid="backtest-scan-slow-execution-notice"]',
    )?.textContent ?? "";
    expect(notice).toContain("等待下一根执行 bar");
    expect(notice).toContain("重新确认");
    expect(notice).toContain("不承诺立即成交");
    expect(document.querySelector('[data-testid="backtest-scan-interval-error"]')).toBeNull();

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const body = scanPost()?.body as {
      signal_intervals: string[];
      execution_interval: string;
    };
    expect(body.signal_intervals).toEqual(["15m", "day"]);
    expect(body.execution_interval).toBe("day");
    expect(document.querySelector('[data-testid="backtest-scan-summary"]')).not.toBeNull();
  });

  it("结果展示 pending 统计的中文标签；旧响应缺失显示未记录而非 0", async () => {
    const wrapper = await mountBacktestScan("admin", {
      scan: () =>
        Promise.resolve(
          jsonResponse({
            ...SCAN_RESPONSE,
            signal_intervals: ["15m", "day"],
            execution_interval: "day",
            results: [
              {
                ...SCAN_RESPONSE.results[0],
                pending_stats: undefined,
              },
            ],
            pending_stats: {
              created: 3,
              executed: 2,
              expired: 1,
              invalidated: 0,
              cancelled: 0,
              replaced: 0,
              risk_rejected: 0,
            },
          }),
        ),
    });
    await openScan(wrapper);
    toggleSignalCheckbox("15m");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const pending = document.querySelector(
      '[data-testid="backtest-scan-pending-stats"]',
    )?.textContent ?? "";
    expect(pending).toContain("创建");
    expect(pending).toContain("已成交");
    expect(pending).toContain("过期");
    expect(pending).toContain("重确认失效");
    expect(document.querySelector('[data-testid="backtest-scan-pending-created"]')?.textContent).toContain(
      "3",
    );
    expect(document.querySelector('[data-testid="backtest-scan-pending-missing"]')).toBeNull();
    // 缺失字段显示“不适用”并置灰；0 值字段同样置灰，不冒充“有活动”。
    const skipped = document.querySelector('[data-testid="backtest-scan-pending-skipped"]');
    expect(skipped?.textContent).toContain("不适用");
    expect(skipped?.classList.contains("is-missing")).toBe(true);
    const riskRejected = document.querySelector('[data-testid="backtest-scan-pending-risk_rejected"]');
    expect(riskRejected?.textContent).toContain("0");
    expect(riskRejected?.classList.contains("is-zero")).toBe(true);
  });

  it("快执行结果整组显示“不适用”，不渲染 14 项 0", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    expect(
      document.querySelector('[data-testid="backtest-scan-pending-not-applicable"]')?.textContent,
    ).toContain("本次无慢执行组合");
    expect(document.querySelector('[data-testid="backtest-scan-pending-created"]')).toBeNull();
    // 标题统一为中文，不再出现英文 pending。
    expect(modalText()).toContain("慢执行待成交统计");
    expect(modalText()).not.toContain("pending");
  });

  it("配置/结果两视图：提交后结果置顶，返回配置可重新扫描", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-config-view"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-results-view"]')).toBeNull();

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-config-view"]')).toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-results-view"]')).not.toBeNull();
    expect(modalText()).toContain("扫描结果");
    expect(document.querySelector('[data-testid="backtest-scan-summary"]')).not.toBeNull();

    clickTestId("backtest-scan-back");
    await flushPromises();
    expect(document.querySelector('[data-testid="backtest-scan-config-view"]')).not.toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-results-view"]')).toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-view-results"]')).not.toBeNull();

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();
    expect(document.querySelector('[data-testid="backtest-scan-results-view"]')).not.toBeNull();
  });

  it("旧扫描响应无 pending_stats 时显示不适用/未记录，不以 0 冒充", async () => {
    const wrapper = await mountBacktestScan("admin", {
      scan: () =>
        Promise.resolve(
          jsonResponse({
            ...SCAN_RESPONSE,
            signal_intervals: ["15m", "day"],
            execution_interval: "day",
            pending_stats: undefined,
            results: [{ ...SCAN_RESPONSE.results[0], pending_stats: undefined }],
          }),
        ),
    });
    await openScan(wrapper);
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    expect(
      document.querySelector('[data-testid="backtest-scan-pending-missing"]')?.textContent,
    ).toContain("未记录");
    expect(document.querySelector('[data-testid="backtest-scan-pending-created"]')).toBeNull();
  });

  it("空信号周期时阻止提交并提示", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    // 默认只选 day，取消后为空。
    toggleSignalCheckbox("day");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-error"]')?.textContent).toContain(
      "请至少选择一个信号周期",
    );
    expect(scanPost()).toBeUndefined();
  });

  it("部分候选失败时展示失败列表，不把失败当 0 成功", async () => {
    const wrapper = await mountBacktestScan("admin", {
      scan: () =>
        Promise.resolve(
          jsonResponse({
            ...SCAN_RESPONSE,
            signal_intervals: ["15m"],
            execution_interval: "5m",
            candidate_count: 2,
            evaluated_count: 2,
            partial: true,
            results: SCAN_RESPONSE.results.slice(0, 1),
            failures: [
              {
                candidate_index: 1,
                signal_interval: "15m",
                execution_interval: "5m",
                params: { fast_window: "10", slow_window: "30", atr_window: "20" },
                code: "CANDIDATE_FAILED",
                message: "候选回测执行异常（引擎内部错误）",
              },
            ],
          }),
        ),
    });
    await openScan(wrapper);
    toggleSignalCheckbox("15m");
    await flushPromises();
    selectByTestId(wrapper, "backtest-scan-execution-interval").vm.$emit("update:value", "5m");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-summary"]')?.textContent).toContain("失败 1");
    expect(document.querySelector('[data-testid="backtest-scan-failures"]')?.textContent).toContain(
      "候选回测执行异常",
    );
    expect(document.querySelector('[data-testid="backtest-scan-failure-next"]')?.textContent).toContain(
      "调整回测区间",
    );
  });

  it("候选计数不自洽时显示未评估数，不把缺失行静默吞掉", async () => {
    const wrapper = await mountBacktestScan("admin", {
      scan: () =>
        Promise.resolve(
          jsonResponse({
            ...SCAN_RESPONSE,
            signal_intervals: ["15m", "day"],
            execution_interval: "5m",
            candidate_count: 4,
            evaluated_count: 3,
            partial: false,
            results: SCAN_RESPONSE.results.slice(0, 1),
            failures: [],
          }),
        ),
    });
    await openScan(wrapper);
    toggleSignalCheckbox("15m");
    await flushPromises();
    selectByTestId(wrapper, "backtest-scan-execution-interval").vm.$emit("update:value", "5m");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const summary = document.querySelector('[data-testid="backtest-scan-summary"]')?.textContent ?? "";
    expect(summary).toContain("候选 4 组");
    expect(summary).toContain("成功 1");
    expect(summary).toContain("未评估 3");
    expect(
      document.querySelector('[data-testid="backtest-scan-not-evaluated"]')?.textContent,
    ).toContain("3 组候选未评估");
  });

  it("数据预检 422（SCAN_DATA_MISSING）显示错误与下一步，不伪装成候选失败", async () => {
    const wrapper = await mountBacktestScan("admin", {
      scan: () =>
        Promise.resolve(
          jsonResponse(
            {
              detail: {
                code: "SCAN_DATA_MISSING",
                message: "品种 rb 在 2025-09-01 至 2025-09-03 内 15m 历史数据不足（12 根，至少需要 200 根）",
                context: { symbol: "rb", interval: "15m", cycle: "signal" },
              },
            },
            422,
          ),
        ),
    });
    await openScan(wrapper);
    toggleSignalCheckbox("15m");
    await flushPromises();
    selectByTestId(wrapper, "backtest-scan-execution-interval").vm.$emit("update:value", "5m");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const error = document.querySelector('[data-testid="backtest-scan-error"]')?.textContent ?? "";
    expect(error).toContain("15m 历史数据不足");
    expect(error).toContain("调整回测区间");
    expect(document.querySelector('[data-testid="backtest-scan-summary"]')).toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-failures"]')).toBeNull();
  });

  it("开始日期晚于结束日期时阻止提交并提示", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    datePicker(wrapper, "backtest-scan-start-date").vm.$emit(
      "update:formatted-value",
      "2026-04-01",
    );
    datePicker(wrapper, "backtest-scan-end-date").vm.$emit(
      "update:formatted-value",
      "2026-03-31",
    );
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-date-error"]')?.textContent).toContain(
      "开始日期不能晚于结束日期",
    );
    clickTestId("backtest-scan-submit");
    await flushPromises();
    expect(scanPost()).toBeUndefined();
  });
});

describe("扫描网格纯函数", () => {
  function validScanInput(overrides: Partial<ScanPayloadInput> = {}): ScanPayloadInput {
    return {
      symbols: ["rb"],
      signalIntervals: ["day"],
      executionInterval: "day",
      params: { fast_window: 10, slow_window: 30, atr_window: 20 },
      gridRows: [{ key: "fast_window", values: "5, 10" }],
      capital: "1000000",
      riskPct: "0.01",
      stopMultiplier: "2",
      startDate: null,
      endDate: null,
      strategyId: SCAN_STRATEGY_ID,
      strategyVersion: 1,
      ...overrides,
    };
  }

  it("缺少策略 id/版本时拒绝构建请求（扫描必须绑定 CODE 版本）", () => {
    expect(buildScanPayload(validScanInput({ strategyId: "" })).error).toContain("缺少策略信息");
    expect(buildScanPayload(validScanInput({ strategyVersion: 0 })).error).toContain(
      "缺少有效的策略版本",
    );
    expect(buildScanPayload(validScanInput({ strategyVersion: 1 })).payload?.strategy_id).toBe(
      SCAN_STRATEGY_ID,
    );
  });

  it("复权方式三值校验：合法值原样输出，非法/缺失默认 ratio", () => {
    expect(DEFAULT_ROLL_ADJUST).toBe("ratio");
    expect(ROLL_ADJUST_OPTIONS.map((item) => item.value)).toEqual(["ratio", "difference", "none"]);
    for (const mode of ["ratio", "difference", "none"] as const) {
      expect(buildScanPayload(validScanInput({ rollAdjust: mode })).payload?.roll_adjust).toBe(mode);
    }
    // 未传、null、非法值都回落到后端默认 ratio。
    expect(buildScanPayload(validScanInput()).payload?.roll_adjust).toBe("ratio");
    expect(normalizeRollAdjust(undefined)).toBe("ratio");
    expect(normalizeRollAdjust(null)).toBe("ratio");
    expect(normalizeRollAdjust("bogus")).toBe("ratio");
    expect(normalizeRollAdjust("none")).toBe("none");
    expect(rollAdjustLabel("difference")).toBe("价差复权（保点数）");
    // 展示层不把未知码冒充 ratio；旧报告占位返回 null。
    expect(rollAdjustLabel("NOT_APPLICABLE")).toBeNull();
    expect(rollAdjustLabel("")).toBeNull();
    expect(rollAdjustLabel("future_mode")).toBe("future_mode");
  });

  it("逗号/中文逗号/空格分隔并去重", () => {
    expect(parseScanValues("5, 10，15 10").values).toEqual([5, 10, 15]);
  });

  it("JSON 数组/对象文本被拒绝", () => {
    expect(parseScanValues("[5, 10]").error).toContain("不支持 JSON 文本");
    expect(parseScanValues('{"fast_window": [5]}').error).toContain("不支持 JSON 文本");
  });

  it("重复参数名与空网格返回中文错误", () => {
    expect(
      buildScanGrid([
        { key: "fast_window", values: "5" },
        { key: "fast_window", values: "10" },
      ]).error,
    ).toContain("重复");
    expect(buildScanGrid([{ key: "", values: "" }]).error).toContain("不能为空");
  });

  it("信号周期规范化与执行周期约束（慢执行合法）", () => {
    expect(normalizeSignalIntervals(["day", "15m", "15m", "5m"])).toEqual(["5m", "15m", "day"]);
    expect(validateScanIntervals([], "day")).toContain("请至少选择一个信号周期");
    expect(validateScanIntervals(["day"], "")).toContain("请选择执行周期");
    // 慢执行不再返回错误；是否提示由 isSlowExecution/slowExecutionNotice 决定。
    expect(validateScanIntervals(["15m"], "day")).toBeNull();
    expect(validateScanIntervals(["15m", "day"], "5m")).toBeNull();
    expect(validateScanIntervals(["1m", "3m", "5m", "15m", "30m"], "1m")).toContain("最多 4 个");
  });

  it("慢执行判定与提示：只在实际存在 signal<execution 时提示", () => {
    expect(isSlowExecution(["15m"], "day")).toBe(true);
    expect(isSlowExecution(["15m", "day"], "day")).toBe(true);
    expect(isSlowExecution(["15m", "day"], "5m")).toBe(false);
    expect(isSlowExecution(["day"], "day")).toBe(false);
    expect(isSlowExecution(["15m"], "")).toBe(false);

    const notice = slowExecutionNotice(["15m"], "day") ?? "";
    expect(notice).toContain("等待下一根执行 bar");
    expect(notice).toContain("重新确认");
    expect(notice).toContain("失效");
    expect(notice).toContain("不承诺立即成交");
    expect(slowExecutionNotice(["day"], "5m")).toBeNull();
  });

  it("pending 统计解析：缺失/空对象返回 null，存在则按中文标签输出", () => {
    expect(pendingStatEntries(undefined)).toBeNull();
    expect(pendingStatEntries(null)).toBeNull();
    expect(pendingStatEntries({})).toBeNull();
    expect(pendingStatEntries("oops")).toBeNull();

    const entries = pendingStatEntries({ created: 2, executed: 1, expired: 1 });
    expect(entries).toEqual([
      { key: "created", label: "创建", value: 2 },
      { key: "executed", label: "已成交", value: 1 },
      { key: "expired", label: "过期", value: 1 },
    ]);
  });

  it("pending 行保留全部字段：缺失为 null（渲染不适用），零值原样保留", () => {
    const rows = pendingStatRows({ created: 2, risk_rejected: 0 });
    expect(rows).not.toBeNull();
    expect(rows).toHaveLength(14);
    expect(rows?.find((row) => row.key === "created")?.value).toBe(2);
    expect(rows?.find((row) => row.key === "risk_rejected")?.value).toBe(0);
    expect(rows?.find((row) => row.key === "skipped")?.value).toBeNull();
    expect(pendingStatRows(undefined)).toBeNull();
    expect(pendingStatRows({})).toBeNull();
  });

  it("候选预览按信号周期升序展开参数组合", () => {
    const preview = buildCandidatePreview(
      ["day", "15m"],
      [{ key: "fast_window", values: "5, 10, 20" }],
      { fast_window: 10, slow_window: 30, atr_window: 20 },
    );
    expect(preview.count).toBe(6);
    expect(preview.labels[0]).toContain("15m · fast_window=5");
  });

  it("候选数超过上限时构建请求返回中文错误", () => {
    const fast = Array.from({ length: 20 }, (_, index) => String(index + 1)).join(",");
    const slow = Array.from({ length: 20 }, (_, index) => String(index + 101)).join(",");
    const built = buildScanPayload({
      symbols: ["rb"],
      signalIntervals: ["1m", "5m", "15m", "30m"],
      executionInterval: "1m",
      params: { fast_window: 10, slow_window: 30, atr_window: 20 },
      gridRows: [
        { key: "fast_window", values: fast },
        { key: "slow_window", values: slow },
      ],
      capital: "1000000",
      riskPct: "0.01",
      stopMultiplier: "2",
      startDate: null,
      endDate: null,
      strategyId: SCAN_STRATEGY_ID,
      strategyVersion: 1,
    });
    expect(built.payload).toBeNull();
    expect(built.error).toContain(`上限 ${MAX_SCAN_CANDIDATES}`);
  });

  it("网格与基础参数组合校验：快线 < 慢线、ATR >= 2", () => {
    const params = { fast_window: 10, slow_window: 30, atr_window: 20 };
    expect(validateScanGridValues({}, params)).toBeNull();
    // 只扫描快线：与基础慢线值比较。
    expect(validateScanGridValues({ fast_window: [5, 10, 20] }, params)).toBeNull();
    expect(validateScanGridValues({ fast_window: [30] }, params)).toContain("必须小于慢线窗口");
    // 两参数同时扫描：按组合交叉校验，任一组合越界即拦截。
    expect(validateScanGridValues({ fast_window: [15], slow_window: [10, 40] }, params)).toContain(
      "必须小于慢线窗口",
    );
    expect(validateScanGridValues({ fast_window: [5, 10], slow_window: [15, 30] }, params)).toBeNull();
    // 只扫描慢线：与基础快线值比较。
    expect(validateScanGridValues({ slow_window: [10] }, params)).toContain("必须小于慢线窗口");
    // ATR 扫描值下限与基础参数一致。
    expect(validateScanGridValues({ atr_window: [1, 3] }, params)).toContain("不能小于 2");
    expect(validateScanGridValues({ atr_window: [2, 5] }, params)).toBeNull();
  });
});
