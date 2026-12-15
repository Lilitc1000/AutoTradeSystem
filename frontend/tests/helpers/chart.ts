/** 单测共享 K 线挂载：合并四个 spec 中几乎相同的 KLineChart 挂载骨架。
 *
 *  TimeShareChart 的挂载语义不同（ECharts mock/props 不同），保留在原 spec
 *  并命名为 `mountTimeShareChart`，不并入这里。
 */

import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";
import { vi } from "vitest";
import type { BarRow } from "../../src/api/market";
import KLineChart from "../../src/components/KLineChart.vue";
import type { ProtectiveLine } from "../../src/lib/protective";
import type { ChartMarker } from "../../src/lib/trade_markers";

export interface KLineChartTestProps {
  bars?: BarRow[];
  interval?: string;
  markers?: ChartMarker[];
  protectiveLines?: ProtectiveLine[];
  focusTs?: number | string | null;
  initialOverlay?: ("MA" | "EMA" | "BOLL")[];
  loadOlder?: (beforeTs: string) => Promise<{ bars: BarRow[]; hasMore: boolean }>;
}

export function mountKLineChart(props: KLineChartTestProps = {}) {
  return mount(KLineChart, {
    props: {
      symbol: "rb",
      interval: "1m",
      initialOverlay: [],
      bars: [],
      ...props,
    },
    global: { plugins: [createPinia()] },
  });
}

export class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

/** 清理 KLineChart 假图表方法及显式传入的 vi.fn mock（各 spec beforeEach 共用）。 */
export function resetKlineMockState(chartMock: Record<string, unknown>, mocks: Array<{ mockClear: () => void }>): void {
  for (const mock of mocks) mock.mockClear();
  for (const value of Object.values(chartMock)) {
    if (typeof value === "function" && "mockClear" in value) {
      (value as { mockClear: () => void }).mockClear();
    }
  }
}

/** 同步执行 rAF 的全局桩：只关心“布局后”的相对顺序，不引入真实 16ms 等待。 */
export function stubSyncRaf(): void {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(0);
    return 1;
  });
  vi.stubGlobal("cancelAnimationFrame", () => undefined);
}
