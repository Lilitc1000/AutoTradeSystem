/** B8-D：策略库「新建策略」入口改为全页向导 `/strategies/new`。
 *
 *  旧 820px 弹窗（模板 + 自定义双入口）已被向导替换，创建交互见
 *  `tests/strategy_wizard.spec.ts`；本文件只保留入口跳转与默认策略选择纯函数。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StrategiesView from "../src/views/StrategiesView.vue";
import { useAuthStore } from "../src/stores/auth";
import { defaultStrategyId } from "../src/lib/strategy_display";
import type { StrategyBrief } from "../src/api/strategies";

const push = vi.fn();
vi.mock("vue-router", () => ({
  useRouter: () => ({ push }),
}));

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

const BRIEF: StrategyBrief = {
  id: 1,
  strategy_id: "strat-1",
  name: "默认趋势策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-15T00:00:00",
  current_version: 1,
  source_template_key: "DEFAULT_TREND_ATR",
};

const CUSTOM: StrategyBrief = {
  ...BRIEF,
  id: 2,
  strategy_id: "strat-2",
  name: "自定义策略",
  source_template_key: null,
};

function fetchStub(input: RequestInfo | URL): Promise<Response> {
  const url = String(input);
  if (url.includes("/api/accounts")) return Promise.resolve(jsonResponse({ accounts: [] }));
  if (url.includes("/api/strategies/instances")) {
    return Promise.resolve(jsonResponse({ instances: [] }));
  }
  if (url.includes("/api/strategies")) {
    return Promise.resolve(jsonResponse({ strategies: [BRIEF] }));
  }
  return Promise.resolve(jsonResponse({}));
}

let wrappers: ReturnType<typeof mount>[] = [];

function mountView(): ReturnType<typeof mount> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const wrapper = mount(
    {
      components: { StrategiesView, NMessageProvider },
      template: `<n-message-provider><StrategiesView /></n-message-provider>`,
    },
    { attachTo: document.body, global: { plugins: [pinia] } },
  );
  wrappers.push(wrapper);
  return wrapper;
}

function clickButton(root: ParentNode, text: string) {
  const button = Array.from(root.querySelectorAll<HTMLButtonElement>("button")).find(
    (item) => (item.textContent ?? "").trim() === text,
  );
  if (!button) throw new Error(`未找到按钮：${text}`);
  button.click();
}

beforeEach(() => {
  push.mockReset();
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", vi.fn(fetchStub));
});

afterEach(() => {
  for (const wrapper of wrappers) wrapper.unmount();
  wrappers = [];
  vi.unstubAllGlobals();
});

describe("新建策略入口（B8-D）", () => {
  it("点击「新建策略」跳转全页向导 /strategies/new", async () => {
    mountView();
    await flushPromises();
    await flushPromises();

    clickButton(document.body, "新建策略");
    expect(push).toHaveBeenCalledWith("/strategies/new");
  });
});

describe("回测默认策略选择（R-22）", () => {
  it("优先默认副本，其次第一条；空列表返回空串", () => {
    expect(defaultStrategyId([BRIEF])).toBe("strat-1");
    expect(defaultStrategyId([CUSTOM, BRIEF])).toBe("strat-1");
    expect(defaultStrategyId([CUSTOM])).toBe("strat-2");
    expect(defaultStrategyId([])).toBe("");
    expect(defaultStrategyId(null)).toBe("");
  });
});
