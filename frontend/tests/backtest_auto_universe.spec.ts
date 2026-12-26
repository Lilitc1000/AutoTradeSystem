/** 回测自动跟踪（滚动品种范围）：
 *  纯函数规整/摘要/并集/失败文案；新建回测隐藏品种树且起止必填、无 symbols 载荷；
 *  列表/详情头部摘要、逐日名单区块（默认仅调整、展开成员、零成员/全空/不适用）；
 *  扫描按钮可见但禁用并常驻说明；取消确认与对比使用同一摘要；旧手动任务不变。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { NDatePicker, NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BacktestView from "../src/features/backtest/BacktestView.vue";
import BacktestCancelModal from "../src/features/backtest/components/BacktestCancelModal.vue";
import BacktestCompareModal from "../src/features/backtest/components/BacktestCompareModal.vue";
import BacktestUniverseTimeline from "../src/features/backtest/components/BacktestUniverseTimeline.vue";
import type { BacktestReport, BacktestRunSummary } from "../src/api/backtest";
import type { StrategyBrief, StrategyDetail } from "../src/api/strategies";
import {
  BACKTEST_AUTO_EMPTY_CHART_TEXT,
  backtestAutoCreateErrorText,
  backtestUniverseHeader,
  chartSymbolUnion,
  normalizeBacktestUniverse,
  runUniverseAuto,
  runUniverseRowText,
  runUniverseSummaryText,
  timelineAllEmpty,
  timelineDisplayDays,
  timelineHasAdjustment,
} from "../src/lib/backtestUniverse";
import { DEFAULT_ROLLING_POLICY, ROLLING_SCAN_DISABLED_TEXT } from "../src/lib/rollingUniverse";
import { useAuthStore } from "../src/stores/auth";
import { INSTRUMENTS } from "./helpers/backtest_fixtures";
import { createFetchStub, jsonResponse } from "./helpers/http";

const ruBtRouterPush = vi.fn();
vi.mock("vue-router", () => ({
  useRouter: () => ({ push: ruBtRouterPush }),
  useRoute: () => ({ params: {} }),
}));

const RU_BT_AUTO_RUN: BacktestRunSummary = {
  run_id: "run-auto",
  owner_id: 1,
  strategy_id: "strat-auto",
  strategy_name: "自动跟踪回测",
  param_version: 2,
  universe: ["rb", "hc", "i"],
  interval_minutes: 1,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-02-01T10:00:00",
  start_date: "2026-01-05T00:00:00",
  end_date: "2026-01-07T00:00:00",
  started_at: null,
  finished_at: null,
  universe_mode: "auto_turnover",
  universe_policy: DEFAULT_ROLLING_POLICY,
  universe_summary: { state: "READY", ready: true, member_union_count: 3, adjustment_count: 2 },
};

const RU_BT_PENDING_RUN: BacktestRunSummary = {
  ...RU_BT_AUTO_RUN,
  run_id: "run-pending",
  status: "PENDING",
  progress: 0,
  universe_summary: { state: "GENERATING", ready: false, label: "名单生成中", member_union_count: null, adjustment_count: null },
  start_date: null,
  end_date: null,
};

const RU_BT_FAILED_RUN: BacktestRunSummary = {
  ...RU_BT_AUTO_RUN,
  run_id: "run-failed",
  status: "FAILED",
  progress: 40,
  error: "backtest failed",
  universe_summary: {
    state: "UNAVAILABLE",
    ready: false,
    label: "名单未生成",
    member_union_count: null,
    adjustment_count: null,
    error: "backtest failed",
  },
};

const RU_BT_MANUAL_RUN: BacktestRunSummary = {
  run_id: "run-manual",
  owner_id: 1,
  strategy_id: "strat-manual",
  strategy_name: "手动回测",
  param_version: 1,
  universe: ["rb", "i"],
  interval_minutes: 15,
  status: "SUCCEEDED",
  progress: 100,
  retry_count: 0,
  error: null,
  created_at: "2026-02-01T09:00:00",
  start_date: "2026-01-05T00:00:00",
  end_date: "2026-01-07T00:00:00",
  started_at: null,
  finished_at: null,
};

const RU_BT_LEGACY_RUN: BacktestRunSummary = {
  ...RU_BT_MANUAL_RUN,
  run_id: "run-legacy",
  strategy_name: null,
  strategy_id: "TREND_ATR",
  universe: [],
};

const RU_BT_REPORT: BacktestReport = {
  run_id: "run-auto",
  config: {
    strategy_type: "USER",
    strategy_name: "自动跟踪回测",
    signal_intervals: ["15m"],
    execution_interval: "1m",
    roll_adjust: "none",
    roll_count: 0,
    universe_policy: DEFAULT_ROLLING_POLICY,
  },
  metrics: { total_return_pct: "12.34", max_drawdown_pct: "3.21", sharpe: "1.23", win_rate_pct: "60", trade_count: 0, roll_count: 0 },
  signal_stats: {},
};

const RU_BT_TIMELINE_RAW = {
  run_id: "run-auto",
  policy: DEFAULT_ROLLING_POLICY,
  policy_hash: "a".repeat(64),
  timeline_hash: "b".repeat(64),
  member_union_count: 3,
  adjustment_count: 2,
  degraded_days: ["2026-01-06"],
  days: [
    {
      effective_trading_day: "2026-01-05",
      as_of_trading_day: "2026-01-02",
      members: [
        { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
        { symbol: "hc", name: "热轧卷板", group: "RETAIL", avg_turnover_yuan: "3000000000" },
      ],
      entered: [],
      removed: [],
    },
    {
      effective_trading_day: "2026-01-06",
      as_of_trading_day: "2026-01-05",
      members: [
        { symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" },
        { symbol: "i", name: "铁矿石", group: "GATE_100K", avg_turnover_yuan: "123456000000" },
      ],
      changes: { entered: ["i"], removed: ["hc"] },
      degraded: true,
      reason_code: "UNIVERSE_DATA_UNAVAILABLE",
    },
    {
      effective_trading_day: "2026-01-07",
      as_of_trading_day: "2026-01-06",
      members: [{ symbol: "i", name: "铁矿石", group: "GATE_100K", avg_turnover_yuan: "123456000000" }],
      entered: [],
      removed: ["rb"],
    },
  ],
};

const RU_BT_AUTO_PLAN = {
  schema_version: 1,
  source: "form_generated",
  universe: DEFAULT_ROLLING_POLICY,
  timeframes: { execution: "1m", evaluation: ["15m"] },
  rules: [{ id: "main", name: "主规则", summary: "15m 趋势", execution: { timeframe: "1m", mode: "next_open" } }],
};

const RU_BT_AUTO_DETAIL = {
  id: 3,
  strategy_id: "strat-auto",
  name: "自动跟踪策略",
  type: "USER",
  owner_id: 1,
  universe: [],
  status: "ACTIVE",
  created_at: "2026-01-01T09:00:00",
  current_version: 2,
  kind: "IR",
  runnable: true,
  universe_mode: "auto_turnover",
  universe_policy: DEFAULT_ROLLING_POLICY,
  plan: RU_BT_AUTO_PLAN,
  params_schema: {},
  code: "",
  versions: [
    {
      version: 2,
      kind: "IR",
      params: {},
      code: "",
      code_hash: null,
      params_schema: {},
      changelog: "自动跟踪",
      created_at: "2026-01-01T09:00:00",
      plan: RU_BT_AUTO_PLAN,
      runnable: true,
    },
  ],
} as unknown as StrategyDetail;

const RU_BT_AUTO_BRIEF: StrategyBrief = {
  id: 3,
  strategy_id: "strat-auto",
  name: "自动跟踪策略",
  type: "USER",
  universe: [],
  status: "ACTIVE",
  created_at: "2026-01-01T09:00:00",
  current_version: 2,
  kind: "IR",
  runnable: true,
};

let ruBtRuns: BacktestRunSummary[] = [];
let ruBtRun: BacktestRunSummary = RU_BT_AUTO_RUN;
let ruBtReport: BacktestReport = RU_BT_REPORT;
let ruBtTimelineStatus = 200;
let ruBtTimelineRaw: unknown = RU_BT_TIMELINE_RAW;
let ruBtJobBodies: Record<string, unknown>[] = [];
let ruBtJobStatus = 200;
let ruBtJobBody: unknown = { run_id: "run-new", status: "PENDING" };
let ruBtAutoDetail: StrategyDetail | null = RU_BT_AUTO_DETAIL;
let ruBtScanCalls = 0;

const ruBtFetch = createFetchStub([
  ({ pathname, method, init }) => {
    if (pathname === "/api/market/instruments") return Promise.resolve(jsonResponse(INSTRUMENTS));
    if (pathname === "/api/users") return Promise.resolve(jsonResponse({ users: [] }));
    if (pathname === "/api/strategies/templates") return Promise.resolve(jsonResponse({ templates: [] }));
    if (pathname === "/api/strategies/strat-auto" && method === "GET") {
      return Promise.resolve(ruBtAutoDetail ? jsonResponse(ruBtAutoDetail) : jsonResponse({ detail: "not found" }, 404));
    }
    if (pathname === "/api/strategies" && method === "GET") return Promise.resolve(jsonResponse({ strategies: [RU_BT_AUTO_BRIEF] }));
    if (pathname === "/api/backtest/jobs" && method === "POST") {
      ruBtJobBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return Promise.resolve(jsonResponse(ruBtJobBody, ruBtJobStatus));
    }
    if (pathname === "/api/backtest/scan" && method === "POST") {
      ruBtScanCalls += 1;
      return Promise.resolve(jsonResponse({ detail: "scan disabled" }, 422));
    }
    if (pathname === "/api/backtest/runs" && method === "GET") return Promise.resolve(jsonResponse({ runs: ruBtRuns }));
    if (method === "GET" && pathname.startsWith("/api/backtest/runs/")) {
      if (pathname.endsWith("/universe")) {
        if (ruBtTimelineStatus !== 200) {
          return Promise.resolve(jsonResponse({ detail: { code: "UNIVERSE_ARTIFACT_MISSING", message: "名单记录缺失" } }, ruBtTimelineStatus));
        }
        return Promise.resolve(jsonResponse(ruBtTimelineRaw));
      }
      if (pathname.endsWith("/trades")) return Promise.resolve(jsonResponse({ run_id: ruBtRun.run_id, total: 0, trades: [] }));
      if (pathname.endsWith("/equity")) return Promise.resolve(jsonResponse({ run_id: ruBtRun.run_id, points: [] }));
      if (pathname === `/api/backtest/runs/${ruBtRun.run_id}`) return Promise.resolve(jsonResponse(ruBtRun));
    }
    if (method === "GET" && pathname === `/api/backtest/reports/${ruBtRun.run_id}`) {
      return Promise.resolve(jsonResponse({ run_id: ruBtRun.run_id, status: ruBtRun.status, error: ruBtRun.error, report: ruBtReport, trades: [] }));
    }
    return undefined;
  },
]);

class RuBtResizeObserver {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

let ruBtWrappers: ReturnType<typeof mount>[] = [];

function ruBtByTestId<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.querySelector<T>(`[data-testid="${id}"]`);
}

function ruBtText(): string {
  return document.body.textContent ?? "";
}

async function ruBtWait(rounds = 6): Promise<void> {
  for (let index = 0; index < rounds; index += 1) await flushPromises();
}

function ruBtMountView(props: { runId?: string } = {}, role: "user" | "admin" = "user"): ReturnType<typeof mount> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role };
  const wrapper = mount(
    {
      components: { BacktestView, NMessageProvider },
      setup() {
        return { runId: props.runId };
      },
      template: `<n-message-provider><BacktestView :run-id="runId" /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  ruBtWrappers.push(wrapper);
  return wrapper;
}

function ruBtMountTimeline(props: Partial<InstanceType<typeof BacktestUniverseTimeline>["$props"]>): ReturnType<typeof mount> {
  return mount(BacktestUniverseTimeline, {
    props: {
      run: RU_BT_AUTO_RUN,
      timeline: null,
      loading: false,
      error: null,
      notApplicable: false,
      ...props,
    },
  });
}

function ruBtClickTab(name: string): void {
  const tab = Array.from(document.querySelectorAll<HTMLElement>(".n-tabs-tab")).find((item) => (item.textContent ?? "").trim() === name);
  if (!tab) throw new Error(`未找到 tab：${name}`);
  tab.click();
}

function ruBtPicker(wrapper: ReturnType<typeof mount>, id: string) {
  return wrapper.findAllComponents(NDatePicker).find((item) => item.attributes("data-testid") === id)!;
}

beforeEach(() => {
  ruBtRuns = [];
  ruBtRun = RU_BT_AUTO_RUN;
  ruBtReport = RU_BT_REPORT;
  ruBtTimelineStatus = 200;
  ruBtTimelineRaw = RU_BT_TIMELINE_RAW;
  ruBtJobBodies = [];
  ruBtJobStatus = 200;
  ruBtJobBody = { run_id: "run-new", status: "PENDING" };
  ruBtAutoDetail = RU_BT_AUTO_DETAIL;
  ruBtScanCalls = 0;
  ruBtRouterPush.mockReset();
  vi.stubGlobal("ResizeObserver", RuBtResizeObserver);
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  Element.prototype.scrollTo = () => {};
  vi.stubGlobal("fetch", vi.fn(ruBtFetch));
});

afterEach(() => {
  for (const wrapper of ruBtWrappers) wrapper.unmount();
  ruBtWrappers = [];
  vi.unstubAllGlobals();
});

describe("回测自动跟踪纯函数", () => {
  it("逐日名单纯函数：按生效日排序、金额换算、变更兜底、默认仅看调整日、区间全空判定", () => {
    const timeline = normalizeBacktestUniverse(RU_BT_TIMELINE_RAW, { runId: "run-auto" });
    expect(timeline.ready).toBe(true);
    expect(timeline.days.map((day) => day.effectiveDay)).toEqual(["2026-01-05", "2026-01-06", "2026-01-07"]);
    expect(timeline.days[1].entered).toEqual(["i"]);
    expect(timeline.days[1].removed).toEqual(["hc"]);
    expect(timeline.days[1].degraded).toBe(true);
    expect(timeline.days[1].members.map((member) => member.avgTurnoverYi)).toEqual(["44.89", "1,234.56"]);
    expect(timeline.days[1].reasonText).toBe("行情数据不可用");
    expect(timeline.memberUnion).toEqual(["rb", "hc", "i"]);
    expect(timeline.memberUnionCount).toBe(3);
    expect(timeline.adjustmentCount).toBe(2);
    expect(timeline.degradedDays).toEqual(["2026-01-06"]);
    expect(timelineDisplayDays(timeline, true).map((day) => day.effectiveDay)).toEqual(["2026-01-06", "2026-01-07"]);
    expect(timelineDisplayDays(timeline, false)).toHaveLength(3);
    expect(timelineHasAdjustment(timeline)).toBe(true);
    expect(timelineAllEmpty(timeline)).toBe(false);

    // 无 changes 时按相邻交易日成员差还原新纳入/移出；首日不视为调整。
    const derived = normalizeBacktestUniverse({
      days: [
        { effective_trading_day: "2026-01-05", members: ["rb", "hc"] },
        { effective_trading_day: "2026-01-06", members: [{ symbol: "rb" }, { symbol: "i" }] },
        { effective_trading_day: "2026-01-07", members: [{ symbol: "i" }] },
      ],
    });
    expect(derived.days[0].entered).toEqual([]);
    expect(derived.days[0].removed).toEqual([]);
    expect(derived.days[1].entered).toEqual(["i"]);
    expect(derived.days[1].removed).toEqual(["hc"]);
    expect(derived.days[2].removed).toEqual(["rb"]);
    expect(derived.adjustmentCount).toBe(2);

    // 未记录逐日数组：ready=false（UI 显示“不适用（历史任务未记录）”，不是空表）。
    expect(normalizeBacktestUniverse({}).ready).toBe(false);
    // 空区间/全部零成员：ready=true 且显式全空。
    expect(timelineAllEmpty(normalizeBacktestUniverse({ days: [] }))).toBe(true);
    expect(
      timelineAllEmpty(
        normalizeBacktestUniverse({
          days: [
            { effective_trading_day: "2026-01-05", members: [] },
            { effective_trading_day: "2026-01-06", members: [] },
          ],
        }),
      ),
    ).toBe(true);
    // 零成员日仍需保留行：成员空、无变更；组件显示“该交易日名单为空，当日不会新开仓。”。
    const zeroDay = normalizeBacktestUniverse({ days: [{ effective_trading_day: "2026-01-05", members: [] }] }).days[0];
    expect(zeroDay.members).toEqual([]);
    expect(zeroDay.blocked).toBe(false);
  });

  it("后端 artifact 形态：顶层 universe_policy + summary 计数/并集/degraded 日，逐日 entry_blocked/degraded/reason 可读", () => {
    const artifact = {
      schema_version: 1,
      run_id: "run-artifact",
      universe_policy: DEFAULT_ROLLING_POLICY,
      policy_hash: "c".repeat(64),
      timeline_hash: "d".repeat(64),
      range: { start_date: "2026-01-05", end_date: "2026-01-06" },
      summary: {
        member_union: ["rb"],
        member_union_count: 1,
        adjustment_count: 0,
        degraded_days: ["2026-01-06"],
        blocked_windows: [],
      },
      days: [
        {
          effective_trading_day: "2026-01-05",
          as_of_trading_day: "2026-01-02",
          entry_blocked: false,
          degraded: false,
          reason: null,
          members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000", total_turnover_yuan: "89780000000", observed_days: 20 }],
          entered: [],
          removed: [],
        },
        {
          effective_trading_day: "2026-01-06",
          as_of_trading_day: "2026-01-05",
          entry_blocked: true,
          degraded: true,
          reason: "UNIVERSE_DATA_UNAVAILABLE",
          reason_message: "日线行情不可用",
          members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000", total_turnover_yuan: "89780000000", observed_days: 20 }],
          entered: [],
          removed: [],
        },
      ],
    };
    const timeline = normalizeBacktestUniverse(artifact);
    expect(timeline.ready).toBe(true);
    expect(timeline.policy).toEqual(DEFAULT_ROLLING_POLICY);
    expect(timeline.policyHash).toBe("c".repeat(64));
    expect(timeline.timelineHash).toBe("d".repeat(64));
    expect(timeline.memberUnion).toEqual(["rb"]);
    expect(timeline.memberUnionCount).toBe(1);
    expect(timeline.adjustmentCount).toBe(0);
    expect(timeline.degradedDays).toEqual(["2026-01-06"]);
    expect(timeline.days[0]).toMatchObject({ blocked: false, degraded: false, reasonText: null });
    expect(timeline.days[0].members[0]).toMatchObject({ symbol: "rb", groupLabel: "散户可做", avgTurnoverYi: "44.89" });
    expect(timeline.days[1]).toMatchObject({ blocked: true, degraded: true, reasonText: "行情数据不可用" });
    expect(timelineDisplayDays(timeline, true)).toEqual([]);
    expect(timelineDisplayDays(timeline, false)).toHaveLength(2);
  });

  it("摘要/兜底：自动任务显示品种数与调整次数；数据未就绪/失败/旧手动任务分层，旧任务不推断为自动", () => {
    const timeline = normalizeBacktestUniverse(RU_BT_TIMELINE_RAW);
    expect(runUniverseAuto(RU_BT_AUTO_RUN)).toBe(true);
    expect(runUniverseAuto(RU_BT_MANUAL_RUN)).toBe(false);
    expect(runUniverseAuto({ status: "SUCCEEDED", universe: ["rb"] })).toBe(false);
    expect(runUniverseAuto({ status: "SUCCEEDED", universe: [] })).toBe(false);
    expect(runUniverseAuto(RU_BT_AUTO_RUN, { config: { universe_policy: DEFAULT_ROLLING_POLICY } })).toBe(true);

    expect(backtestUniverseHeader(RU_BT_AUTO_RUN, null).text).toBe("自动跟踪 · 3 个品种 · 2 次调整");
    expect(backtestUniverseHeader({ ...RU_BT_AUTO_RUN, universe_summary: null }, timeline).text).toBe("自动跟踪 · 3 个品种 · 2 次调整");
    // 后端实际派生摘要：PENDING/RUNNING=GENERATING，失败/取消=UNAVAILABLE（都不是 0 个品种）。
    expect(RU_BT_PENDING_RUN.universe_summary).toMatchObject({ state: "GENERATING", ready: false, member_union_count: null });
    expect(RU_BT_FAILED_RUN.universe_summary).toMatchObject({ state: "UNAVAILABLE", ready: false, member_union_count: null });
    expect(backtestUniverseHeader(RU_BT_PENDING_RUN, null).text).toBe("自动跟踪 · 名单生成中");
    expect(backtestUniverseHeader(RU_BT_FAILED_RUN, null).text).toBe("自动跟踪");
    expect(backtestUniverseHeader({ ...RU_BT_AUTO_RUN, status: "CANCELLED", universe_summary: RU_BT_FAILED_RUN.universe_summary }, null).text).toBe("自动跟踪");
    expect(backtestUniverseHeader({ ...RU_BT_AUTO_RUN, universe_summary: null }, null).text).toBe("自动跟踪");
    expect(runUniverseRowText(RU_BT_AUTO_RUN)).toBe("自动跟踪 · 3 个品种 · 2 次调整");
    expect(runUniverseRowText(RU_BT_PENDING_RUN)).toBe("自动跟踪 · 名单生成中");
    expect(runUniverseSummaryText(RU_BT_MANUAL_RUN)).toBe("rb, i");
    expect(runUniverseRowText(RU_BT_MANUAL_RUN)).toBe("rb, i");
    expect(runUniverseRowText(RU_BT_LEGACY_RUN)).toBe("-");
    expect(runUniverseRowText(RU_BT_AUTO_RUN)).not.toBe("-");
  });

  it("图表品种并集：曾进入名单的品种 ∪ 实际成交品种；无成交时为空数组，不回退默认 rb", () => {
    const timeline = normalizeBacktestUniverse(RU_BT_TIMELINE_RAW);
    expect(chartSymbolUnion(timeline, [{ symbol: "hc" }, { symbol: "j" }])).toEqual(["rb", "hc", "i", "j"]);
    expect(chartSymbolUnion(timeline, [])).toEqual(["rb", "hc", "i"]);
    expect(chartSymbolUnion(normalizeBacktestUniverse({ days: [] }), [])).toEqual([]);
    expect(chartSymbolUnion(null, [{ symbol: "rb" }])).toEqual(["rb"]);
    expect(chartSymbolUnion(null, [])).toEqual([]);
    expect(BACKTEST_AUTO_EMPTY_CHART_TEXT).toBe("回测区间内没有可显示品种。");
  });

  it("创建失败文案映射：缺日期/区间不可评估/内存预算/其他 universe 错误；非自动返回 null", () => {
    expect(backtestAutoCreateErrorText({ code: "ROLLING_BACKTEST_RANGE_REQUIRED", status: 422 }, true)).toBe("请选择回测起止日期。");
    expect(backtestAutoCreateErrorText({ code: "UNIVERSE_NO_EVALUABLE_DAY", status: 422 }, true)).toBe(
      "所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。",
    );
    expect(backtestAutoCreateErrorText({ code: "ROLLING_BACKTEST_MEMORY_LIMIT", status: 422 }, true)).toBe(
      "回测区间内名单与行情数据超出内存预算，请缩短回测区间后重试。",
    );
    expect(backtestAutoCreateErrorText({ code: "UNIVERSE_POLICY_INVALID", status: 422 }, true)).toBe(
      "所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。",
    );
    expect(backtestAutoCreateErrorText({ code: "UNIVERSE_NO_EVALUABLE_DAY" }, false)).toBeNull();
    expect(backtestAutoCreateErrorText(new Error("boom"), true)).toBeNull();
  });
});

describe("回测列表、取消确认与对比", () => {
  it("列表：自动任务显示摘要/名单生成中/失败兜底；旧手动任务保持代码列表或 -，自动任务不显示 - 冒充", async () => {
    ruBtRuns = [RU_BT_AUTO_RUN, RU_BT_PENDING_RUN, RU_BT_FAILED_RUN, RU_BT_MANUAL_RUN, RU_BT_LEGACY_RUN];
    ruBtMountView({}, "admin");
    await ruBtWait();

    const rows = Array.from(document.querySelectorAll<HTMLElement>('[data-testid="backtest-run-row"]'));
    expect(rows).toHaveLength(5);
    expect(rows[0].textContent).toContain("自动跟踪 · 3 个品种 · 2 次调整");
    expect(rows[1].textContent).toContain("自动跟踪 · 名单生成中");
    expect(rows[2].textContent).toContain("自动跟踪");
    expect(rows[2].textContent).not.toContain("名单生成中");
    expect(rows[3].textContent).toContain("rb, i");
    expect(rows[3].textContent).not.toContain("自动跟踪");
    expect(rows[4].textContent).toContain("-");
    expect(rows[4].textContent).not.toContain("自动跟踪");
    for (const row of rows.slice(0, 3)) {
      const summary = row.querySelector('[data-testid="backtest-run-universe"]')?.textContent ?? "";
      expect(summary).not.toBe("-");
      expect(summary).not.toMatch(/(^|\s)-(\s|$)/);
    }
    expect(rows[0].querySelector('[data-testid="backtest-run-universe"]')?.textContent).toBe("自动跟踪 · 3 个品种 · 2 次调整");
  });

  it("取消确认与对比的品种栏使用同一摘要；手动任务保持代码列表", async () => {
    const cancelAuto = mount(BacktestCancelModal, { props: { show: true, target: RU_BT_AUTO_RUN, cancelling: false }, attachTo: document.body });
    await flushPromises();
    expect(ruBtText()).toContain("确定取消回测任务");
    expect(ruBtText()).toContain("自动跟踪回测");
    expect(ruBtText()).toContain("自动跟踪 · 3 个品种 · 2 次调整");
    cancelAuto.unmount();
    document.body.innerHTML = "";

    const cancelManual = mount(BacktestCancelModal, { props: { show: true, target: RU_BT_MANUAL_RUN, cancelling: false }, attachTo: document.body });
    await flushPromises();
    expect(ruBtText()).toContain("手动回测 · rb, i");
    expect(ruBtText()).not.toContain("自动跟踪 ·");
    cancelManual.unmount();
    document.body.innerHTML = "";

    const compare = mount(BacktestCompareModal, {
      props: {
        show: true,
        loading: false,
        error: null,
        reports: [
          { run: RU_BT_AUTO_RUN, report: RU_BT_REPORT },
          {
            run: RU_BT_MANUAL_RUN,
            report: { ...RU_BT_REPORT, run_id: "run-manual", config: { ...RU_BT_REPORT.config, universe_policy: undefined } },
          },
        ],
      },
      attachTo: document.body,
    });
    await flushPromises();
    expect(ruBtText()).toContain("品种");
    expect(ruBtText()).toContain("自动跟踪 · 3 个品种 · 2 次调整");
    expect(ruBtText()).toContain("rb, i");
    compare.unmount();
    document.body.innerHTML = "";
  });
});

describe("新建回测 · 自动跟踪", () => {
  it("隐藏品种树并展示只读自动范围；起止日期必填，未选齐禁用提交且不发请求", async () => {
    ruBtMountView();
    await ruBtWait();
    ruBtByTestId<HTMLButtonElement>("backtest-create")!.click();
    await ruBtWait();

    expect(ruBtByTestId("backtest-auto-universe")?.textContent).toContain("自动跟踪（散户可做 · 最近 20 个交易日日均成交额 ≥ 20 亿元）");
    expect(ruBtByTestId("backtest-auto-universe")?.textContent).toContain("回测区间内按每个交易日收盘后评估的名单逐日运行；无需再选择手动品种。");
    expect(ruBtByTestId("backtest-auto-universe")?.textContent).toContain("名单由历史数据逐日重建，以报告中的逐日名单为准。");
    expect(ruBtByTestId("backtest-instrument-select")).toBeNull();
    expect(ruBtText()).toContain("回测区间（必填）");
    expect(ruBtByTestId("backtest-auto-date-hint")?.textContent).toBe("请选择回测起止日期。");
    const submit = ruBtByTestId<HTMLButtonElement>("backtest-create-submit")!;
    expect(submit.disabled).toBe(true);
    submit.click();
    await ruBtWait();
    expect(ruBtJobBodies).toHaveLength(0);
  });

  it("选齐起止后提交：载荷不带 symbols，携带自动策略版本与日期；失败映射为可行动文案且保留弹窗", async () => {
    const wrapper = ruBtMountView();
    await ruBtWait();
    ruBtByTestId<HTMLButtonElement>("backtest-create")!.click();
    await ruBtWait();

    ruBtPicker(wrapper, "backtest-start-date").vm.$emit("update:formatted-value", "2026-01-05");
    await flushPromises();
    ruBtPicker(wrapper, "backtest-end-date").vm.$emit("update:formatted-value", "2026-01-07");
    await ruBtWait();
    expect(ruBtByTestId("backtest-auto-date-hint")).toBeNull();
    expect(ruBtByTestId<HTMLButtonElement>("backtest-create-submit")!.disabled).toBe(false);

    ruBtByTestId<HTMLButtonElement>("backtest-create-submit")!.click();
    await ruBtWait();

    expect(ruBtJobBodies).toHaveLength(1);
    const body = ruBtJobBodies[0];
    expect(body).not.toHaveProperty("symbols");
    expect(body).toMatchObject({ strategy_id: "strat-auto", strategy_version: 2, start_date: "2026-01-05", end_date: "2026-01-07" });

    // 第二次打开：区间无法生成名单时给可行动中文，弹窗保留。
    ruBtJobStatus = 422;
    ruBtJobBody = { detail: { code: "UNIVERSE_NO_EVALUABLE_DAY", message: "no evaluable day" } };
    ruBtByTestId<HTMLButtonElement>("backtest-create")!.click();
    await ruBtWait();
    ruBtPicker(wrapper, "backtest-start-date").vm.$emit("update:formatted-value", "2026-01-05");
    await flushPromises();
    ruBtPicker(wrapper, "backtest-end-date").vm.$emit("update:formatted-value", "2026-01-07");
    await ruBtWait();
    ruBtByTestId<HTMLButtonElement>("backtest-create-submit")!.click();
    await ruBtWait();
    expect(ruBtJobBodies).toHaveLength(2);
    expect(ruBtByTestId("backtest-create-error")?.textContent).toContain("所选区间内无法生成自动跟踪名单，请调整起止日期或检查历史数据后重试。");
    expect(ruBtByTestId("backtest-create-modal")).not.toBeNull();
  });

  it("自动回测开始晚于结束：阻止提交并显示中文区间提示", async () => {
    const wrapper = ruBtMountView();
    await ruBtWait();
    ruBtByTestId<HTMLButtonElement>("backtest-create")!.click();
    await ruBtWait();
    ruBtPicker(wrapper, "backtest-start-date").vm.$emit("update:formatted-value", "2026-01-08");
    await flushPromises();
    ruBtPicker(wrapper, "backtest-end-date").vm.$emit("update:formatted-value", "2026-01-07");
    await ruBtWait();
    expect(ruBtByTestId("backtest-date-error")?.textContent).toContain("开始日期不能晚于结束日期");
    ruBtByTestId<HTMLButtonElement>("backtest-create-submit")!.click();
    await ruBtWait();
    expect(ruBtJobBodies).toHaveLength(0);
    expect(ruBtByTestId("backtest-create-error")?.textContent).toContain("开始日期不能晚于结束日期");
  });
});

describe("回测详情 · 自动跟踪逐日名单与扫描禁用", () => {
  it("头部摘要取逐日统计；默认仅看调整日、可看全部，展开成员含分组/成交额；移出标“仅平仓”，退化为数据不足提示", async () => {
    ruBtRun = { ...RU_BT_AUTO_RUN, universe_summary: null };
    ruBtRuns = [ruBtRun];
    ruBtMountView({ runId: "run-auto" });
    await ruBtWait(8);

    expect(ruBtByTestId("backtest-universe-summary")?.textContent).toBe("自动跟踪 · 3 个品种 · 2 次调整");
    expect(ruBtByTestId("backtest-universe-summary")?.getAttribute("title")).toBe("按回测区间历史数据逐日评估，不代表当前自动跟踪名单。");
    expect(ruBtByTestId("backtest-universe-timeline")).not.toBeNull();
    expect(ruBtText()).toContain("按回测区间内的历史数据逐日评估；以下名单与当前条件试算结果可能不同。");

    // 默认只看有调整的交易日（首日无调整不显示）。
    expect(ruBtByTestId("backtest-universe-day-2026-01-05")).toBeNull();
    expect(ruBtByTestId("backtest-universe-day-2026-01-06")).not.toBeNull();
    expect(ruBtByTestId("backtest-universe-day-2026-01-07")).not.toBeNull();

    // 关闭开关后显示全部交易日。
    ruBtByTestId<HTMLElement>("backtest-universe-only-adjusted")!.click();
    await ruBtWait(2);
    expect(ruBtByTestId("backtest-universe-day-2026-01-05")).not.toBeNull();

    // 展开 01-06：展示成员、分组、成交额。
    ruBtByTestId<HTMLButtonElement>("backtest-universe-toggle-2026-01-06")!.click();
    await ruBtWait(2);
    const members = ruBtByTestId("backtest-universe-members-2026-01-06");
    expect(members).not.toBeNull();
    expect(members!.textContent).toContain("rb");
    expect(members!.textContent).toContain("螺纹钢");
    expect(members!.textContent).toContain("散户可做");
    expect(members!.textContent).toContain("44.89");
    expect(members!.textContent).toContain("i");
    expect(members!.textContent).toContain("铁矿石");
    expect(members!.textContent).toContain("10 万门槛");
    expect(members!.textContent).toContain("1,234.56");
    expect(members!.textContent).toContain("当日日均成交额（亿元）");

    const row0606 = ruBtByTestId("backtest-universe-day-2026-01-06")!;
    expect(row0606.textContent).toContain("hc");
    expect(row0606.textContent).toContain("（仅平仓）");
    const row0707 = ruBtByTestId("backtest-universe-day-2026-01-07")!;
    expect(row0707.textContent).toContain("rb");
    expect(row0707.textContent).toContain("（仅平仓）");

    expect(ruBtByTestId("backtest-universe-timeline")!.textContent).toContain("数据不足");
    expect(ruBtByTestId("backtest-universe-timeline")!.textContent).toContain("行情数据不足：当日沿用上一份名单，下一交易日暂停新开仓。");
    expect(ruBtByTestId("backtest-universe-timeline")!.textContent).toContain("移出仅表示不再新开仓，不表示真实持仓已经退出。");
    expect(ruBtText()).not.toContain("undefined");
  });

  it("区间名单始终为空：逐日区块显式空态，图表显示无品种空态而不是回退默认 rb", async () => {
    ruBtRun = { ...RU_BT_AUTO_RUN, universe_summary: null };
    ruBtRuns = [ruBtRun];
    ruBtTimelineRaw = { run_id: "run-auto", policy: DEFAULT_ROLLING_POLICY, days: [] };
    ruBtMountView({ runId: "run-auto" });
    await ruBtWait(8);

    expect(ruBtByTestId("backtest-universe-all-empty")?.textContent).toBe("回测区间内名单始终为空。");
    expect(ruBtByTestId("backtest-universe-table")).toBeNull();
    expect(ruBtByTestId("backtest-universe-day-2026-01-05")).toBeNull();

    ruBtClickTab("K 线买卖点");
    await ruBtWait(3);
    expect(ruBtByTestId("backtest-chart-empty")?.textContent).toContain("回测区间内没有可显示品种。");
    expect(ruBtByTestId("backtest-chart-empty")?.textContent).not.toContain("当前周期暂无 K 线数据");
  });

  it("逐日名单未记录（404）显式“不适用（历史任务未记录）”，不显示空表或错误", async () => {
    ruBtRuns = [RU_BT_AUTO_RUN];
    ruBtTimelineStatus = 404;
    ruBtMountView({ runId: "run-auto" });
    await ruBtWait(8);
    expect(ruBtByTestId("backtest-universe-not-applicable")?.textContent).toBe("不适用（历史任务未记录）");
    expect(ruBtByTestId("backtest-universe-table")).toBeNull();
    expect(ruBtByTestId("backtest-universe-error")).toBeNull();
    expect(ruBtByTestId("backtest-universe-all-empty")).toBeNull();
  });

  it("逐日名单加载失败可重试恢复；错误不伪装成“不适用”", async () => {
    ruBtRuns = [RU_BT_AUTO_RUN];
    ruBtTimelineStatus = 500;
    ruBtMountView({ runId: "run-auto" });
    await ruBtWait(8);
    expect(ruBtByTestId("backtest-universe-error")?.textContent).toContain("跟踪名单加载失败。");
    expect(ruBtByTestId("backtest-universe-not-applicable")).toBeNull();
    expect(ruBtByTestId("backtest-universe-table")).toBeNull();

    ruBtTimelineStatus = 200;
    ruBtTimelineRaw = RU_BT_TIMELINE_RAW;
    ruBtByTestId<HTMLButtonElement>("backtest-universe-retry")!.click();
    await ruBtWait(8);
    expect(ruBtByTestId("backtest-universe-error")).toBeNull();
    expect(ruBtByTestId("backtest-universe-day-2026-01-06")).not.toBeNull();
  });

  it("自动跟踪策略扫描：按钮可见但禁用并常驻说明，点击不打开扫描弹窗、不发扫描请求", async () => {
    ruBtRuns = [RU_BT_AUTO_RUN];
    ruBtMountView({ runId: "run-auto" }, "admin");
    await ruBtWait(8);

    const scan = ruBtByTestId<HTMLButtonElement>("backtest-scan");
    expect(scan).not.toBeNull();
    expect(scan!.disabled).toBe(true);
    expect(ruBtByTestId("scan-auto-disabled")?.textContent).toBe(ROLLING_SCAN_DISABLED_TEXT);
    expect(ruBtByTestId("scan-auto-disabled")?.textContent).toBe("自动跟踪策略暂不支持参数扫描。可改用回测，或选择「手动选择」品种的策略。");
    scan!.click();
    await ruBtWait(3);
    expect(ruBtByTestId("backtest-scan-modal")).toBeNull();
    expect(ruBtScanCalls).toBe(0);
  });
});

describe("逐日名单组件状态", () => {
  it("待运行/失败/加载中/加载失败/不适用/无调整/零成员日均有明确中文状态", async () => {
    const pending = ruBtMountTimeline({ run: RU_BT_PENDING_RUN });
    expect(pending.get('[data-testid="backtest-universe-pending"]').text()).toBe("名单生成中，任务完成后可查看逐日名单。");
    pending.unmount();

    const failed = ruBtMountTimeline({ run: RU_BT_FAILED_RUN });
    expect(failed.get('[data-testid="backtest-universe-failed"]').text()).toBe("任务未成功完成，未生成逐日名单。");
    failed.unmount();

    const loading = ruBtMountTimeline({ loading: true });
    expect(loading.get('[data-testid="backtest-universe-loading"]').text()).toContain("正在加载逐日名单…");
    loading.unmount();

    const error = ruBtMountTimeline({ error: "network" });
    expect(error.get('[data-testid="backtest-universe-error"]').text()).toContain("跟踪名单加载失败。");
    await error.get('[data-testid="backtest-universe-retry"]').trigger("click");
    expect(error.emitted("retry")).toHaveLength(1);
    error.unmount();

    const notApplicable = ruBtMountTimeline({ notApplicable: true });
    expect(notApplicable.get('[data-testid="backtest-universe-not-applicable"]').text()).toBe("不适用（历史任务未记录）");
    notApplicable.unmount();

    // 无调整：默认提示并可关闭开关查看每日名单。
    const noChangesTimeline = normalizeBacktestUniverse({
      days: [
        { effective_trading_day: "2026-01-05", members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }] },
        { effective_trading_day: "2026-01-06", members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }] },
      ],
    });
    const noChanges = ruBtMountTimeline({ timeline: noChangesTimeline });
    expect(noChanges.get('[data-testid="backtest-universe-no-changes"]').text()).toContain("回测区间内名单无调整。");
    expect(noChanges.text()).toContain("关闭「仅看有调整的交易日」可查看每个交易日的名单。");
    noChanges.unmount();

    // 零成员日：显式说明当日不会新开仓，不提供成员展开按钮。
    const zeroTimeline = normalizeBacktestUniverse({
      days: [
        { effective_trading_day: "2026-01-05", members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }] },
        { effective_trading_day: "2026-01-06", members: [], entered: [], removed: ["rb"] },
      ],
    });
    const zero = ruBtMountTimeline({ timeline: zeroTimeline });
    expect(zero.get('[data-testid="backtest-universe-zero-2026-01-06"]').text()).toBe("该交易日名单为空，当日不会新开仓。");
    expect(zero.find('[data-testid="backtest-universe-toggle-2026-01-06"]').exists()).toBe(false);
    expect(zero.get('[data-testid="backtest-universe-day-2026-01-06"]').text()).toContain("0 个");
    zero.unmount();

    // 评估未生效日（阻断但未退化）：显示阻断标记与“当日不开新仓”；不冒充数据不足。
    const blockedTimeline = normalizeBacktestUniverse({
      days: [
        { effective_trading_day: "2026-01-05", members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }] },
        {
          effective_trading_day: "2026-01-06",
          members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }],
          entry_blocked: true,
          degraded: false,
          reason: "UNIVERSE_SNAPSHOT_MISSING",
        },
      ],
    });
    const blocked = ruBtMountTimeline({ timeline: blockedTimeline });
    await blocked.get('[data-testid="backtest-universe-only-adjusted"]').trigger("click");
    await nextTick();
    expect(blocked.get('[data-testid="backtest-universe-day-2026-01-06"]').text()).toContain("1");
    expect(blocked.text()).toContain("评估未生效");
    expect(blocked.text()).toContain("评估未生效：当日不开新仓，沿用上一份生效名单。");
    expect(blocked.get('[data-testid="backtest-universe-degraded-note"]').text()).toContain("存在评估未生效或数据不足的交易日");
    blocked.unmount();

    // 仅数据不足日（未阻断开仓）：显示 degradedNote，不能用阻断说明替代。
    const degradedTimeline = normalizeBacktestUniverse({
      days: [
        { effective_trading_day: "2026-01-05", members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }] },
        {
          effective_trading_day: "2026-01-06",
          members: [{ symbol: "rb", name: "螺纹钢", group: "RETAIL", avg_turnover_yuan: "4489000000" }],
          degraded: true,
          reason_code: "UNIVERSE_DATA_UNAVAILABLE",
        },
      ],
    });
    const degraded = ruBtMountTimeline({ timeline: degradedTimeline });
    await degraded.get('[data-testid="backtest-universe-only-adjusted"]').trigger("click");
    await nextTick();
    expect(degraded.text()).toContain("数据不足");
    expect(degraded.text()).toContain("行情数据不足：当日沿用上一份名单，下一交易日暂停新开仓。");
    expect(degraded.text()).not.toContain("评估未生效：当日不开新仓");
    degraded.unmount();
  });
});
