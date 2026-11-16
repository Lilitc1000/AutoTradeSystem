/** B8-D 实例监控时间线：events 分页拉取 + 本地 rule 过滤 + 200 上限风险回归。
 *
 *  后端 events 路由没有 rule_id 过滤且 limit 取最早 N 条；若只拉一页再本地过滤，
 *  多规则品种会漏掉该规则最新事件。本用例固定「main 规则事件只在第 2 页」，
 *  必须分页后才可见；事件量超过上限时必须显式提示不完整。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import InstanceStatePanel from "../src/components/InstanceStatePanel.vue";
import type {
  InstanceStateResponse,
  StrategyInstance,
  StrategyStateEvent,
} from "../src/api/strategies";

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

const INSTANCE: StrategyInstance = {
  instance_id: "inst-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: 318,
  execution_environment: "SIM",
  bound_at: "2026-11-15T09:00:00+08:00",
  status: "RUNNING",
  subscriptions: [{ symbol: "rb", interval: "15m" }],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-11-15T09:00:00+08:00",
  updated_at: "2026-11-15T10:00:00+08:00",
};

const STATE: InstanceStateResponse = {
  instance_id: "inst-1",
  strategy_id: "strat-1",
  schema_version: 1,
  status: "RUNNING",
  runtime_kind: "IR",
  plan_source: "form_generated",
  last_event_seq: 400,
  heartbeat_at: "2026-11-15T10:30:00+08:00",
  updated_at: "2026-11-15T10:30:00+08:00",
  source: "db",
  symbols: {
    rb: {
      ownership: null,
      position: null,
      data_gap: false,
      last_bars: { "15m": "2026-11-15T10:30:00+08:00" },
      rules: {
        main: {
          machine_state: "stage_1",
          phase: "观察",
          reason: "waiting",
          error_state: "NORMAL",
          data_gap: false,
          last_bars: {},
          last_event_seq: 400,
          updated_at: "2026-11-15T10:30:00+08:00",
        },
      },
      declared: {},
      updated_at: "2026-11-15T10:30:00+08:00",
    },
  },
};

function event(seq: number, ruleId: string): StrategyStateEvent {
  return {
    schema_version: 1,
    instance_id: "inst-1",
    seq,
    event_type: "SIGNAL",
    severity: "INFO",
    ts: "2026-11-15T10:30:00+08:00",
    bar_close_ts: "2026-11-15T10:30:00+08:00",
    symbol: "rb",
    rule_id: ruleId,
    timeframe: "15m",
    payload: {},
    reason: "cross_over",
  };
}

let eventRequests = 0;

function eventsPage(url: URL): { items: StrategyStateEvent[]; has_more: boolean; next_seq: number } {
  eventRequests += 1;
  const since = Number(url.searchParams.get("since_seq") ?? "0");
  const items = Array.from({ length: 200 }, (_, index) => {
    const seq = since + index + 1;
    // 第 1 页全是其他规则；main 规则事件只在第 2 页（201–205）。
    const ruleId = seq >= 201 && seq <= 205 ? "main" : "other";
    return event(seq, ruleId);
  });
  return { items, has_more: since < 200, next_seq: since + 200 };
}

function fetchStub(input: RequestInfo | URL): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1");
  if (url.pathname.endsWith("/state")) return Promise.resolve(jsonResponse(STATE));
  if (url.pathname.endsWith("/events")) return Promise.resolve(jsonResponse(eventsPage(url)));
  return Promise.resolve(jsonResponse({}));
}

let wrappers: ReturnType<typeof mount>[] = [];

async function mountPanel() {
  const pinia = createPinia();
  setActivePinia(pinia);
  const wrapper = mount(InstanceStatePanel, {
    props: { strategyId: "strat-1", instances: [INSTANCE], accounts: [], executionText: "15m 下一根开盘" },
    attachTo: document.body,
    global: { plugins: [pinia] },
  });
  wrappers.push(wrapper);
  await flushPromises();
  await flushPromises();
  return wrapper;
}

function byTestId<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.querySelector<T>(`[data-testid="${id}"]`);
}

beforeEach(() => {
  eventRequests = 0;
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("实例监控时间线（B8-D events 分页）", () => {
  it("分页拉取后再按 rule_id 过滤：第 1 页没有该规则事件也能显示", async () => {
    await mountPanel();
    byTestId<HTMLButtonElement>("monitor-timeline-rb-main")!.click();
    await flushPromises();
    await flushPromises();

    expect(eventRequests).toBe(2);
    expect(document.body.textContent).toContain("该规则事件 5 条，显示最近 5 条");
    const seqs = Array.from(document.querySelectorAll(".timeline-item .event-meta")).map(
      (item) => item.textContent ?? "",
    );
    expect(seqs).toHaveLength(5);
    expect(seqs.join(" ")).toContain("#205");
    expect(seqs.join(" ")).toContain("#201");
    expect(byTestId("monitor-events-truncated")).toBeNull();
  });

  it("超过分页上限时提示事件可能不完整，不静默截断", async () => {
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://127.0.0.1");
      if (url.pathname.endsWith("/state")) {
        return Promise.resolve(jsonResponse({ ...STATE, last_event_seq: 100_000 }));
      }
      eventRequests += 1;
      const since = Number(url.searchParams.get("since_seq") ?? "0");
      return Promise.resolve(
        jsonResponse({
          items: Array.from({ length: 200 }, (_, index) => event(since + index + 1, "main")),
          has_more: true,
          next_seq: since + 200,
        }),
      );
    }));

    await mountPanel();
    byTestId<HTMLButtonElement>("monitor-timeline-rb-main")!.click();
    await flushPromises();
    for (let i = 0; i < 12; i += 1) await flushPromises();

    expect(eventRequests).toBeGreaterThan(1);
    expect(byTestId("monitor-events-truncated")).not.toBeNull();
    expect(document.body.textContent).toContain("时间线从最新事件向前加载");
  });
});
