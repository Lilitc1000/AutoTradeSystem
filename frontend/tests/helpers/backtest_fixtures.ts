/** 回测视图单测共享 fixture 与挂载骨架。
 *
 *  覆盖 `BacktestView` 创建弹窗/报告页的最小行情+策略数据；各 spec 只替换
 *  fetch 路由表与断言，不重复手抄同一份 fixture。
 */

import { flushPromises, mount } from "@vue/test-utils";
import { NMessageProvider } from "naive-ui";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import BacktestView from "../../src/features/backtest/BacktestView.vue";
import { useAuthStore } from "../../src/stores/auth";

export class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

export const INSTRUMENTS = {
  instruments: [
    {
      symbol: "rb",
      name: "螺纹钢",
      exchange: "SHFE",
      multiplier: "10",
      tick_size: "1",
      last_close: 3500,
      prev_close: 3480,
      change_pct: 0.5,
      liquidity_group: "RETAIL",
      default_selected: true,
    },
  ],
  liquidity_meta: { stale: false, default_symbols: ["rb"] },
};

export const STRATEGY = {
  id: 1,
  strategy_id: "strat-1",
  name: "测试策略",
  type: "USER",
  universe: ["rb"],
  status: "ACTIVE",
  created_at: "2026-11-13T00:00:00",
  current_version: 1,
  source_template_key: "DEFAULT_TREND_ATR",
};

export const DETAIL = {
  ...STRATEGY,
  code: "class S: pass",
  params_schema: {},
  versions: [
    {
      version: 1,
      params: {},
      code: "class S: pass",
      code_hash: null,
      params_schema: {},
      changelog: "",
      created_at: "2026-11-13T00:00:00",
    },
  ],
};

/** 挂载 BacktestView（router-view 承载，支持 `/backtest` 与 `/backtest/:runId`）。 */
export async function mountBacktestView(path: string): Promise<{
  wrapper: ReturnType<typeof mount>;
  router: ReturnType<typeof createRouter>;
}> {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "e2e", role: "user" };
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/backtest", name: "backtest", component: BacktestView },
      { path: "/backtest/:runId", name: "backtest-detail", component: BacktestView, props: true },
    ],
  });
  await router.push(path);
  await router.isReady();
  const wrapper = mount(
    {
      components: { NMessageProvider },
      template: `<n-message-provider><router-view /></n-message-provider>`,
    },
    { global: { plugins: [pinia, router] } },
  );
  return { wrapper, router };
}

/** 打开新建弹窗（NModal teleport 到 body）。 */
export async function openBacktestCreateModal(wrapper: ReturnType<typeof mount>): Promise<void> {
  await flushPromises();
  await flushPromises();
  await wrapper.get('[data-testid="backtest-create"]').trigger("click");
  await flushPromises();
  await flushPromises();
}
