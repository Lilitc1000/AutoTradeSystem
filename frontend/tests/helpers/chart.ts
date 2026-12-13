/** 单测共享 K 线挂载：合并四个 spec 中几乎相同的 KLineChart 挂载骨架。
 *
 *  TimeShareChart 的挂载语义不同（ECharts mock/props 不同），保留在原 spec
 *  并命名为 `mountTimeShareChart`，不并入这里。
 */

import { mount } from "@vue/test-utils";
import { createPinia } from "pinia";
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
