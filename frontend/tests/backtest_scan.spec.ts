/** 参数扫描表单与入口权限。
 *
 *  覆盖：
 *  - admin 才能看到扫描入口；普通用户不渲染；
 *  - 扫描资格按策略最新版本：IR/CODE 且 runnable 可扫描，LEGACY/不可运行不出现；
 *  - IR 固定取最新版本 PLAN：品种/周期只读、候选=网格组合、roll_adjust=none；CODE 保持原口径；
 *  - 扫描中可取消等待（U-07）；
 *  - 扫描表单：无 JSON textarea、品种分组多选（全选/清空/至少 1 个）、结构化网格行、
 *    可选起止日期，提交请求带 start_date/end_date；
 *  - 信号周期多选 + 单执行周期；慢执行只提示不阻断；空选择/候选超限在请求前中文阻断；
 *  - 配置/结果两视图：提交后结果置顶，可返回配置重新扫描；
 *  - 结果展示 pending 统计中文标签；快执行整组“不适用”，旧响应缺失显示“未记录”而非 0；
 *  - 网格值只接受逗号/空格分隔的整数（0/负数按字段 min/max 判断），JSON 文本/非法组合在请求前被拦截。
 *
 *  真实权限与扫描执行由后端/E2E 覆盖；这里只验证前端表单与请求载荷。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NCheckboxGroup, NDatePicker, NInput, NSelect, NTreeSelect } from "naive-ui";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import { SCAN_IR_PLAN, SCAN_PARAMS, SCAN_PARAMS_SCHEMA, SCAN_STRATEGY_ID, scanStrategyDetail } from "./helpers/backtest_scan";
import {
  DEFAULT_ROLL_ADJUST,
  MAX_SCAN_CANDIDATES,
  ROLL_ADJUST_OPTIONS,
  buildCandidatePreview,
  buildScanGrid,
  buildScanParamFields,
  buildScanPayload,
  isSlowExecution,
  normalizeRollAdjust,
  normalizeSignalIntervals,
  parseScanValues,
  pendingStatEntries,
  pendingStatRows,
  rollAdjustLabel,
  scanDefaultGridValues,
  scanParamDefaults,
  slowExecutionNotice,
  validateScanGridValues,
  validateScanIntervals,
  type ScanParamField,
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
    { symbol: "rb", name: "螺纹钢", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
    { symbol: "ag", name: "白银", exchange: "SHFE", liquidity_group: "RETAIL", default_selected: true },
    { symbol: "jm", name: "焦煤", exchange: "DCE", liquidity_group: "RETAIL", default_selected: true },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb", "ag", "jm"] },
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

const SCAN_FIELDS: ScanParamField[] = buildScanParamFields(SCAN_PARAMS_SCHEMA, SCAN_PARAMS);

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
  /** 策略详情响应；missing 模拟策略已删除，ir 模拟最新版本为 IR（可扫描），
   *  ir-many-eval 模拟 IR PLAN 评估周期 >4，float-only/ir-float-only 模拟无可扫描整数参数。 */
  strategyDetail?: "ok" | "missing" | "ir" | "ir-many-eval" | "float-only" | "ir-float-only";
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
        if (options.strategyDetail === "missing") {
          return Promise.resolve(jsonResponse({ detail: "策略不存在" }, 404));
        }
        if (options.strategyDetail === "ir") {
          return Promise.resolve(jsonResponse(scanStrategyDetail(SCAN_STRATEGY_ID, "IR")));
        }
        if (options.strategyDetail === "float-only") {
          const detail = scanStrategyDetail();
          const schema = {
            stop_multiplier: { type: "float", label: "止损 ATR 倍数", default: 2, min: 0.5 },
          };
          return Promise.resolve(
            jsonResponse({
              ...detail,
              params_schema: schema,
              versions: detail.versions.map((version) => ({ ...version, params_schema: schema })),
            }),
          );
        }
        if (options.strategyDetail === "ir-float-only") {
          const detail = scanStrategyDetail(SCAN_STRATEGY_ID, "IR");
          const schema = {
            stop_multiplier: { type: "float", label: "止损 ATR 倍数", default: 2, min: 0.5 },
          };
          return Promise.resolve(
            jsonResponse({
              ...detail,
              params_schema: schema,
              versions: detail.versions.map((version) => ({ ...version, params_schema: schema })),
            }),
          );
        }
        if (options.strategyDetail === "ir-many-eval") {
          const detail = scanStrategyDetail(SCAN_STRATEGY_ID, "IR");
          const plan = {
            ...SCAN_IR_PLAN,
            timeframes: { execution: "3m", evaluation: ["1m", "3m", "5m", "15m", "30m"] },
          };
          return Promise.resolve(
            jsonResponse({
              ...detail,
              versions: detail.versions.map((version) =>
                version.version === 2 ? { ...version, plan } : version,
              ),
            }),
          );
        }
        return Promise.resolve(jsonResponse(scanStrategyDetail()));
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

  it("策略最新版本为 IR 且可运行时显示扫描按钮", async () => {
    const wrapper = await mountBacktestScan("admin", {
      report: {
        run_id: "run-1",
        config: { strategy_type: "USER", kind: "IR" },
        metrics: {},
        signal_stats: {},
      },
      strategyDetail: "ir",
    });
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(true);
    // 扫描资格按最新版本判定，而不是直接信报告 kind。
    expect(calls.some((call) => call.url.includes("/api/strategies/"))).toBe(true);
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
      strategy_version: 2,
    });
    // 旧单值 interval 已删除，不保留双路径。
    expect(scanPost()?.body).not.toHaveProperty("interval");
  });

  it("扫描值低于 schema 下限时中文提示且不发请求", async () => {
    const wrapper = await mountBacktestScan("admin");
    await openScan(wrapper);

    // 切换到 ATR 窗口（schema min=2），扫描值 1 低于下限。
    selectByTestId(wrapper, "backtest-scan-grid-key-0").vm.$emit("update:value", "atr_window");
    inputByTestId(wrapper, "backtest-scan-grid-values-0").vm.$emit("update:value", "1");
    await flushPromises();
    clickTestId("backtest-scan-submit");
    await flushPromises();

    expect(document.querySelector('[data-testid="backtest-scan-error"]')?.textContent).toContain(
      "不能小于 2",
    );
    expect(scanPost()).toBeUndefined();
  });

  it("策略没有整数参数时提示并禁止提交", async () => {
    const wrapper = await mountBacktestScan("admin", { strategyDetail: "float-only" });
    await openScan(wrapper);
    expect(document.querySelector('[data-testid="backtest-scan-no-params"]')?.textContent).toContain(
      "该策略没有可扫描的整数参数",
    );
    const submit = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-submit"]');
    expect(submit?.disabled).toBe(true);
    expect(scanPost()).toBeUndefined();
    // 空参数库时不渲染基础参数输入。
    expect(document.querySelector('[data-testid="backtest-scan-param-stop_multiplier"]')).toBeNull();
    expect(wrapper.text()).toContain("参数扫描");
  });

  it("IR 最新版本可扫描：按 PLAN 固定品种/周期、无复权控件、候选=网格组合", async () => {
    const wrapper = await mountBacktestScan("admin", { strategyDetail: "ir" });
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-modal"]')).not.toBeNull();
    // 明确告知 IR 按执行计划固定品种/周期。
    expect(
      document.querySelector('[data-testid="backtest-scan-ir-plan-locked"]')?.textContent,
    ).toContain("执行计划固定品种与周期");
    // IR 不适用复权：不渲染复权选择器，改为简短说明。
    expect(document.querySelector('[data-testid="backtest-scan-roll-adjust"]')).toBeNull();
    expect(
      document.querySelector('[data-testid="backtest-scan-roll-adjust-ir-note"]')?.textContent,
    ).toContain("不适用复权");

    // 品种/信号周期/执行周期全部只读；值来自最新版本 PLAN（ag/rb、15m+60m、3m）。
    const tree = wrapper
      .findAllComponents(NTreeSelect)
      .find((item) => item.attributes("data-testid") === "backtest-scan-instruments");
    expect(tree?.props("disabled")).toBe(true);
    const group = wrapper
      .findAllComponents(NCheckboxGroup)
      .find((item) => item.attributes("data-testid") === "backtest-scan-signal-intervals");
    expect(group?.props("disabled")).toBe(true);
    const exec = selectByTestId(wrapper, "backtest-scan-execution-interval");
    expect(exec.props("value")).toBe("3m");
    expect(exec.props("disabled")).toBe(true);
    expect(
      document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-symbols-all"]')?.disabled,
    ).toBe(true);
    expect(
      document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-symbols-clear"]')?.disabled,
    ).toBe(true);

    // IR 候选只算参数网格组合（默认 3 个 fast_window 值），不乘两个评估周期。
    expect(
      document.querySelector('[data-testid="backtest-scan-candidate-count"]')?.textContent,
    ).toContain("候选 3 组");
    const previewText =
      document.querySelector('[data-testid="backtest-scan-candidate-preview"]')?.textContent ?? "";
    expect(previewText).toContain("15m · fast_window=10");
    expect(previewText).not.toContain("60m");

    // 基础参数/网格仍由 schema 的 int 字段动态生成；IR 默认网格按字段 min/max（fast_window 默认 10）。
    expect(document.querySelector('[data-testid="backtest-scan-param-fast_window"]')).not.toBeNull();
    expect(document.querySelectorAll('[data-testid="backtest-scan-grid-row"]').length).toBe(1);
    expect(inputByTestId(wrapper, "backtest-scan-grid-values-0").props("value")).toBe("10, 11, 12");

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const body = scanPost()?.body as Record<string, unknown>;
    expect(body.symbols).toEqual(["ag", "rb"]);
    expect(body.signal_intervals).toEqual(["15m", "60m"]);
    expect(body.execution_interval).toBe("3m");
    expect(body.roll_adjust).toBe("none");
    // 后端按版本识别 kind，前端不新增 strategy_kind 协议字段。
    expect(body).not.toHaveProperty("strategy_kind");
    expect(document.querySelector('[data-testid="backtest-scan-summary"]')).not.toBeNull();
    // IR 结果区说明：实际评估周期以执行计划为准，行内展示最短周期。
    expect(
      document.querySelector('[data-testid="backtest-scan-ir-result-note"]')?.textContent,
    ).toContain("实际评估周期以执行计划");
  });

  it("IR 的 PLAN 评估周期超过 4 个不阻断（CODE 仍限 4）", async () => {
    const wrapper = await mountBacktestScan("admin", { strategyDetail: "ir-many-eval" });
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-interval-error"]')).toBeNull();
    // 候选仍只算参数网格（默认 3 组），5 个评估周期不乘入。
    expect(
      document.querySelector('[data-testid="backtest-scan-candidate-count"]')?.textContent,
    ).toContain("候选 3 组");

    clickTestId("backtest-scan-submit");
    await flushPromises();
    await flushPromises();

    const body = scanPost()?.body as { signal_intervals: string[] };
    expect(body.signal_intervals).toEqual(["1m", "3m", "5m", "15m", "30m"]);
  });

  it("IR 最新版本没有整数参数时提示并禁止提交，仍不渲染复权控件", async () => {
    const wrapper = await mountBacktestScan("admin", { strategyDetail: "ir-float-only" });
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-no-params"]')?.textContent).toContain(
      "该策略没有可扫描的整数参数",
    );
    const submit = document.querySelector<HTMLButtonElement>('[data-testid="backtest-scan-submit"]');
    expect(submit?.disabled).toBe(true);
    expect(scanPost()).toBeUndefined();
    expect(document.querySelector('[data-testid="backtest-scan-roll-adjust"]')).toBeNull();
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
    // 最大回撤是风险幅度而非方向涨跌，结果行不得借用跌绿（text-down）。
    expect(
      document.querySelectorAll('[data-testid="backtest-scan-result-row"] .text-down'),
    ).toHaveLength(0);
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
    expect(notice).toContain("等待下一根执行周期 K 线");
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
      fields: SCAN_FIELDS,
      ...overrides,
    };
  }

  it("缺少策略 id/版本时拒绝构建请求（扫描必须绑定策略最新版本）", () => {
    expect(buildScanPayload(validScanInput({ strategyId: "" })).error).toContain("缺少策略信息");
    expect(buildScanPayload(validScanInput({ strategyVersion: 0 })).error).toContain(
      "缺少有效的策略版本",
    );
    expect(buildScanPayload(validScanInput({ strategyVersion: 1 })).payload?.strategy_id).toBe(
      SCAN_STRATEGY_ID,
    );
    expect(buildScanPayload(validScanInput({ fields: [] })).error).toContain(
      "没有可扫描的整数参数",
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

  it("IR 扫描强制 roll_adjust=none，CODE/缺省保留用户选择且不发 strategy_kind", () => {
    const ir = buildScanPayload(validScanInput({ strategyKind: "IR", rollAdjust: "difference" }));
    expect(ir.error).toBeNull();
    expect(ir.payload?.roll_adjust).toBe("none");
    // 后端按版本识别 kind；不新增协议字段。
    expect(ir.payload).not.toHaveProperty("strategy_kind");

    const code = buildScanPayload(validScanInput({ strategyKind: "CODE", rollAdjust: "difference" }));
    expect(code.payload?.roll_adjust).toBe("difference");
    // 缺省 kind 保持 CODE 旧行为（normalize 到用户选择/ratio）。
    const legacy = buildScanPayload(validScanInput({ rollAdjust: "ratio" }));
    expect(legacy.payload?.roll_adjust).toBe("ratio");
  });

  it("IR 没有 int 参数时与 CODE 一样拒绝构建请求", () => {
    const built = buildScanPayload(validScanInput({ strategyKind: "IR", fields: [] }));
    expect(built.payload).toBeNull();
    expect(built.error).toContain("没有可扫描的整数参数");
  });

  it("逗号/中文逗号/空格分隔并去重", () => {
    expect(parseScanValues("5, 10，15 10").values).toEqual([5, 10, 15]);
  });

  it("接受整数（含 0/负数），仍拒绝非整数与 JSON 文本", () => {
    expect(parseScanValues("-3, 0，3")).toEqual({ values: [-3, 0, 3], error: null });
    expect(parseScanValues("0").values).toEqual([0]);
    expect(parseScanValues("-3, -3, 3").values).toEqual([-3, 3]);
    expect(parseScanValues("1.5").error).toContain("不是整数");
    expect(parseScanValues("-0.5").error).toContain("不是整数");
    expect(parseScanValues("abc").error).toContain("不是整数");
    expect(parseScanValues("[5, 10]").error).toContain("不支持 JSON 文本");
  });

  it("JSON 数组/对象文本被拒绝", () => {
    expect(parseScanValues("[5, 10]").error).toContain("不支持 JSON 文本");
    expect(parseScanValues('{"fast_window": [5]}').error).toContain("不支持 JSON 文本");
  });

  it("重复参数名与空网格返回中文错误", () => {
    expect(
      buildScanGrid(
        [
          { key: "fast_window", values: "5" },
          { key: "fast_window", values: "10" },
        ],
        SCAN_FIELDS,
      ).error,
    ).toContain("重复");
    expect(buildScanGrid([{ key: "", values: "" }], SCAN_FIELDS).error).toContain("不能为空");
  });

  it("信号周期规范化与执行周期约束（慢执行合法）", () => {
    expect(normalizeSignalIntervals(["day", "15m", "15m", "5m"])).toEqual(["5m", "15m", "day"]);
    expect(validateScanIntervals([], "day")).toContain("请至少选择一个信号周期");
    expect(validateScanIntervals(["day"], "")).toContain("请选择执行周期");
    // 慢执行不再返回错误；是否提示由 isSlowExecution/slowExecutionNotice 决定。
    expect(validateScanIntervals(["15m"], "day")).toBeNull();
    expect(validateScanIntervals(["15m", "day"], "5m")).toBeNull();
    expect(validateScanIntervals(["1m", "3m", "5m", "15m", "30m"], "1m")).toContain("最多 4 个");
    expect(validateScanIntervals(["1m", "3m", "5m", "15m", "30m"], "1m", "CODE")).toContain(
      "最多 4 个",
    );
    // IR 评估周期来自 PLAN，不受 CODE 的 4 个上限；仍校验非空与周期合法。
    expect(validateScanIntervals(["1m", "3m", "5m", "15m", "30m"], "1m", "IR")).toBeNull();
    expect(validateScanIntervals([], "1m", "IR")).toContain("请至少选择一个信号周期");
    expect(validateScanIntervals(["bogus"], "1m", "IR")).toContain("不受支持");
  });

  it("IR 默认网格值按字段 min/max 生成，避免打开弹窗即超限", () => {
    expect(
      scanDefaultGridValues({ key: "window", label: "窗口", defaultValue: 10, min: 2, max: null }),
    ).toEqual([10, 11, 12]);
    // max 小于默认跨步时去重并夹在 max，不再固定 5,10,20。
    expect(
      scanDefaultGridValues({ key: "window", label: "窗口", defaultValue: 10, min: 2, max: 10 }),
    ).toEqual([10]);
    expect(
      scanDefaultGridValues({ key: "window", label: "窗口", defaultValue: 20, min: 2, max: 16 }),
    ).toEqual([16]);
    // 允许 0/负数的字段按 min/max 生成合法值。
    expect(
      scanDefaultGridValues({ key: "bias", label: "偏移", defaultValue: 0, min: -5, max: 5 }),
    ).toEqual([0, 1, 2]);
  });

  it("慢执行判定与提示：只在实际存在 signal<execution 时提示", () => {
    expect(isSlowExecution(["15m"], "day")).toBe(true);
    expect(isSlowExecution(["15m", "day"], "day")).toBe(true);
    expect(isSlowExecution(["15m", "day"], "5m")).toBe(false);
    expect(isSlowExecution(["day"], "day")).toBe(false);
    expect(isSlowExecution(["15m"], "")).toBe(false);

    const notice = slowExecutionNotice(["15m"], "day") ?? "";
    expect(notice).toContain("等待下一根执行周期 K 线");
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
      SCAN_FIELDS,
    );
    expect(preview.count).toBe(6);
    expect(preview.labels[0]).toContain("15m · fast_window=5");
  });

  it("IR 候选只算参数网格组合，预览用最短评估周期展示；CODE 仍乘信号周期", () => {
    const gridRows = [{ key: "fast_window", values: "5, 10, 20" }];
    const params = { fast_window: 10, slow_window: 30, atr_window: 20 };
    const ir = buildCandidatePreview(
      ["60m", "15m"],
      gridRows,
      params,
      SCAN_FIELDS,
      "IR",
    );
    // 2 个评估周期不乘入候选数，只算 3 个网格组合。
    expect(ir.count).toBe(3);
    expect(ir.labels[0]).toContain("15m · fast_window=5");
    expect(ir.labels.some((label) => label.includes("60m"))).toBe(false);

    const code = buildCandidatePreview(
      ["60m", "15m"],
      gridRows,
      params,
      SCAN_FIELDS,
      "CODE",
    );
    expect(code.count).toBe(6);
    expect(code.labels.some((label) => label.includes("60m"))).toBe(true);
  });

  it("候选数超过上限时构建请求返回中文错误", () => {
    const fast = Array.from({ length: 20 }, (_, index) => String(index + 2)).join(",");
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
      fields: SCAN_FIELDS,
    });
    expect(built.payload).toBeNull();
    expect(built.error).toContain(`上限 ${MAX_SCAN_CANDIDATES}`);
  });

  it("IR 候选上限只按网格组合计算，不乘信号周期；CODE 保持原口径", () => {
    const values = Array.from({ length: 10 }, (_, index) => String(index + 3)).join(",");
    const input = validScanInput({
      signalIntervals: ["1m", "3m", "5m", "15m"],
      executionInterval: "1m",
      gridRows: [
        { key: "fast_window", values },
        { key: "slow_window", values },
      ],
    });
    // IR：10 × 10 = 100 个网格组合，不乘 4 个评估周期 → 不超限。
    const ir = buildScanPayload({ ...input, strategyKind: "IR" });
    expect(ir.error).toBeNull();
    expect(ir.payload?.grid.fast_window).toHaveLength(10);
    // CODE 回归：4 × 100 = 400，仍按原口径超限。
    const code = buildScanPayload({ ...input, strategyKind: "CODE" });
    expect(code.payload).toBeNull();
    expect(code.error).toContain(`上限 ${MAX_SCAN_CANDIDATES}`);
  });

  it("扫描字段按 schema 只保留 int，默认值优先取版本 params", () => {
    const fields = buildScanParamFields(SCAN_PARAMS_SCHEMA, { fast_window: 7 });
    expect(fields.map((field) => field.key)).toEqual(["fast_window", "slow_window", "atr_window"]);
    const defaults = scanParamDefaults(fields, { slow_window: 50 });
    expect(defaults).toEqual({ fast_window: 7, slow_window: 50, atr_window: 18 });
    // 缺少版本取值时回落 schema 默认值。
    expect(scanParamDefaults(fields, null)).toEqual({
      fast_window: 7,
      slow_window: 34,
      atr_window: 18,
    });
  });

  it("网格值校验按 schema min/max，不再有快线/慢线固定规则", () => {
    expect(validateScanGridValues({}, SCAN_FIELDS)).toBeNull();
    expect(validateScanGridValues({ fast_window: [5, 10, 20] }, SCAN_FIELDS)).toBeNull();
    // 快线扫描值 30 不再被“必须小于慢线”拦截；只受 schema 约束。
    expect(validateScanGridValues({ fast_window: [30] }, SCAN_FIELDS)).toBeNull();
    expect(validateScanGridValues({ atr_window: [1] }, SCAN_FIELDS)).toContain("不能小于 2");
    expect(validateScanGridValues({ atr_window: [2, 5] }, SCAN_FIELDS)).toBeNull();
    const capped: ScanParamField[] = [
      { key: "window", label: "窗口", defaultValue: 5, min: 2, max: 10 },
    ];
    expect(validateScanGridValues({ window: [11] }, capped)).toContain("不能大于 10");
    expect(validateScanGridValues({ window: [0] }, capped)).toContain("不能小于 2");
    // 非整数仍拒绝（文案不再限定“正整数”）。
    expect(validateScanGridValues({ window: [2.5] }, capped)).toContain("必须是整数");
    // 字段 min≤0 时，0/负数合法，只按 min/max 判定。
    const signed: ScanParamField[] = [
      { key: "bias", label: "偏移", defaultValue: 0, min: -5, max: 5 },
    ];
    expect(validateScanGridValues({ bias: [-3, 0, 3] }, signed)).toBeNull();
    expect(validateScanGridValues({ bias: [-6] }, signed)).toContain("不能小于 -5");
    expect(validateScanGridValues({ bias: [6] }, signed)).toContain("不能大于 5");
    // 字段不存在仍需报错。
    expect(validateScanGridValues({ missing: [1] }, signed)).toContain("不支持参数");
  });

  it("字段 min≤0 时负整数/0 网格值可提交（与后端 schema 一致）", () => {
    const signed: ScanParamField[] = [
      { key: "bias", label: "偏移", defaultValue: 0, min: -5, max: 5 },
    ];
    const built = buildScanPayload(
      validScanInput({
        params: { bias: 0 },
        gridRows: [{ key: "bias", values: "-3, 0, 3" }],
        fields: signed,
      }),
    );
    expect(built.error).toBeNull();
    expect(built.payload?.grid).toEqual({ bias: [-3, 0, 3] });
  });
});
