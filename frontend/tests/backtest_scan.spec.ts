/** B6.5 参数扫描表单与入口权限。
 *
 *  覆盖：
 *  - admin 才能看到扫描入口；普通用户不渲染；
 *  - 扫描中可取消等待（U-07）；
 *  - 扫描表单：无 JSON textarea、品种分组多选（全选/清空/至少 1 个）、结构化网格行、
 *    可选起止日期，提交请求带 start_date/end_date；
 *  - 扫描不发送执行周期（后端未使用，避免假控件），只保留单信号周期；
 *  - 网格值只接受逗号/空格分隔的正整数，JSON 文本/非法组合在请求前被拦截。
 *
 *  真实权限与扫描执行由后端/E2E 覆盖；这里只验证前端表单与请求载荷。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NDatePicker, NInput, NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import { buildScanGrid, parseScanValues, validateScanGridValues } from "../src/lib/backtest_scan";
import { useAuthStore } from "../src/stores/auth";
import BacktestView from "../src/views/BacktestView.vue";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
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
  strategy_id: "TREND_ATR",
  strategy_name: null,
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
  config: { strategy_type: "TREND_ATR" },
  metrics: {},
  signal_stats: {},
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
}

async function mountView(role: "admin" | "user", options: MountOptions = {}) {
  calls = [];
  const pinia = createPinia();
  setActivePinia(pinia);
  const auth = useAuthStore();
  auth.user = { id: 1, username: "e2e", role };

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
      if (url.includes("/api/market/instruments")) return Promise.resolve(jsonResponse(INSTRUMENTS));
      if (url.includes("/api/backtest/scan")) {
        return options.scan
          ? options.scan(init)
          : Promise.resolve(jsonResponse({ grid: {}, results: [] }));
      }
      if (url.includes("/reports/")) {
        return Promise.resolve(jsonResponse({ run_id: "run-1", status: "SUCCEEDED", error: null, report: REPORT, trades: [] }));
      }
      if (url.includes("/trades")) return Promise.resolve(jsonResponse({ run_id: "run-1", total: 0, trades: [] }));
      if (url.includes("/equity")) return Promise.resolve(jsonResponse({ run_id: "run-1", points: [] }));
      if (url.includes("/api/backtest/runs/")) return Promise.resolve(jsonResponse(RUN));
      if (url.includes("/api/backtest/runs")) return Promise.resolve(jsonResponse({ runs: [RUN] }));
      return Promise.resolve(jsonResponse({}));
    }),
  );

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: "/backtest", component: { template: "<div />" } }],
  });
  await router.push("/backtest");
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      template: `<n-message-provider><BacktestView run-id="run-1" /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  wrappers.push(wrapper);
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

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("BacktestView 参数扫描入口（F-28）", () => {
  it("admin 选中内置策略任务时显示参数扫描按钮", async () => {
    const wrapper = await mountView("admin");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(true);
  });

  it("普通用户选中同一任务时不渲染扫描按钮，也不显示 admin 范围筛选", async () => {
    const wrapper = await mountView("user");
    expect(wrapper.find('[data-testid="backtest-scan"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="backtest-scope"]').exists()).toBe(false);
  });

  it("扫描中可取消等待：中断长请求并退出 loading（U-07）", async () => {
    const signals: AbortSignal[] = [];
    const wrapper = await mountView("admin", {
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

describe("参数扫描表单（B6.5 / R-11.7/11.8/11.9）", () => {
  it("弹窗没有 JSON 文本域，品种用分组多选并支持全选/清空", async () => {
    const wrapper = await mountView("admin");
    await openScan(wrapper);

    expect(document.querySelector('[data-testid="backtest-scan-modal"]')).not.toBeNull();
    expect(document.querySelectorAll('[data-testid="backtest-scan-modal"] textarea').length).toBe(0);
    expect(document.querySelector('[data-testid="backtest-scan-instruments"]')).not.toBeNull();
    // 后端扫描未使用执行周期，弹窗不再保留假控件；只保留单信号周期。
    expect(document.querySelector('[data-testid="backtest-scan-execution-interval"]')).toBeNull();
    expect(document.querySelector('[data-testid="backtest-scan-signal-interval"]')).not.toBeNull();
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
    const wrapper = await mountView("admin");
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
    const wrapper = await mountView("admin");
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
    const wrapper = await mountView("admin");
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
    const wrapper = await mountView("admin");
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
      interval: "day",
      params: { fast_window: 10, slow_window: 30, atr_window: 20 },
      start_date: "2026-01-01",
      end_date: "2026-03-31",
      grid: { fast_window: [5, 10, 20] },
    });
    // 执行周期不参与扫描，payload 不应出现该字段。
    expect(scanPost()?.body).not.toHaveProperty("execution_interval");
  });

  it("网格快线值 >= 慢线值时中文提示且不发请求", async () => {
    const wrapper = await mountView("admin");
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

  it("开始日期晚于结束日期时阻止提交并提示", async () => {
    const wrapper = await mountView("admin");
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
