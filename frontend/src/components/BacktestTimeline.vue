<script setup lang="ts">
/** 回测状态时间线 tab：信号 → 下一根执行周期开盘 → 成交/取消。
 *
 *  - 有 API（`GET /api/backtest/runs/{id}/timeline`）用真实 Parquet 数据；
 *    旧报告无文件时后端返回空集合，页面显示「该报告未包含状态时间线」；
 *  - 回测时间线最早在上（与实盘实时时间线相反）；
 *  - 信号时间 = payload.signal_bar_close_ts（回退 bar_close_ts），执行时间 =
 *    payload.execution_open_ts，成交/取消时间 = 事件 `ts`，三者分列不混用；
 *  - 不设多根 TTL：只展示取消原因，不显示「剩余等待根数」；
 *  - 点击条目 emit 给父页面定位 K 线（父页面切图表并加载该品种）。
 */
import { computed, onMounted, ref, watch } from "vue";
import { NAlert, NButton, NEmpty, NSelect, NSpace, NSpin } from "naive-ui";
import { backtestApi, type BacktestReport, type BacktestTimelineQuery } from "../api/backtest";
import type { StrategyStateEvent } from "../api/strategies";
import { errorText } from "../lib/errors";
import { eventTypeOptions, sortEventsOldest } from "../lib/instance_monitor";
import StateEventTimeline from "./StateEventTimeline.vue";

const props = defineProps<{
  runId: string;
  report: BacktestReport | null;
  symbols: string[];
}>();

const emit = defineEmits<{ locate: [event: StrategyStateEvent] }>();

const items = ref<StrategyStateEvent[]>([]);
const total = ref(0);
const hasMore = ref(false);
const loading = ref(false);
const error = ref<string | null>(null);
const symbolFilter = ref<string>("");
const ruleFilter = ref<string>("");
const typeFilter = ref<string>("");

const symbolOptions = computed(() => [
  { label: "全部品种", value: "" },
  ...[...new Set([...props.symbols, ...items.value.map((item) => item.symbol ?? "")])]
    .filter(Boolean)
    .sort()
    .map((symbol) => ({ label: symbol, value: symbol })),
]);

const ruleOptions = computed(() => {
  const fromReport = (props.report?.config.rules ?? []).map((rule) => ({
    label: rule.name ? `${rule.name}（${rule.id}）` : rule.id,
    value: rule.id,
  }));
  if (fromReport.length) return [{ label: "全部规则", value: "" }, ...fromReport];
  return [
    { label: "全部规则", value: "" },
    ...[...new Set(items.value.map((item) => item.rule_id ?? ""))].filter(Boolean).map((ruleId) => ({ label: ruleId, value: ruleId })),
  ];
});

const eventTypeOptionList = eventTypeOptions();

const isLegacyReport = computed(() => {
  const kind = String(props.report?.config.kind ?? "").toUpperCase();
  return kind !== "IR" && kind !== "CODE";
});

const timeframeChain = computed(() => {
  const cfg = props.report?.config;
  if (!cfg) return "—";
  const signals = cfg.signal_intervals?.join(" / ") || "—";
  const execution = cfg.execution_interval || "—";
  const rules = (cfg.rules ?? []).map((rule) => rule.name || rule.id).join(" / ");
  return `${signals} 评估 → ${execution} 下一根开盘${rules ? ` · 规则 ${rules}` : ""}`;
});

/** 每品种分组；组内保持 seq 升序（最早在上）。 */
const groups = computed(() => {
  const map = new Map<string, StrategyStateEvent[]>();
  for (const item of items.value) {
    const symbol = item.symbol || "（实例级）";
    const list = map.get(symbol) ?? [];
    list.push(item);
    map.set(symbol, list);
  }
  return [...map.entries()].map(([symbol, list]) => ({
    symbol,
    events: sortEventsOldest(list),
  }));
});

let _seq = 0;

function query(offset: number): BacktestTimelineQuery {
  return {
    offset,
    limit: 500,
    symbol: symbolFilter.value || null,
    rule_id: ruleFilter.value || null,
    event_type: typeFilter.value || null,
  };
}

async function load(reset = true) {
  if (!props.runId) return;
  const seq = ++_seq;
  loading.value = true;
  error.value = null;
  try {
    const offset = reset ? 0 : items.value.length;
    const resp = await backtestApi.timeline(props.runId, query(offset));
    if (seq !== _seq) return;
    items.value = reset ? resp.items : [...items.value, ...resp.items];
    total.value = resp.total;
    hasMore.value = resp.has_more;
  } catch (e) {
    if (seq !== _seq) return;
    if (reset) {
      items.value = [];
      total.value = 0;
      hasMore.value = false;
    }
    error.value = errorText(e, "状态时间线加载失败");
  } finally {
    if (seq === _seq) loading.value = false;
  }
}

function onFilterChange() {
  void load(true);
}

function onLocate(event: StrategyStateEvent) {
  if (event.symbol) emit("locate", event);
}

watch(
  () => props.runId,
  () => {
    items.value = [];
    total.value = 0;
    hasMore.value = false;
    void load(true);
  },
);

onMounted(() => {
  void load(true);
});
</script>

<template>
  <div class="timeline-tab">
    <div class="timeline-head">
      <div class="chain-text num">{{ timeframeChain }}</div>
      <n-space :size="6" align="center" wrap>
        <n-select
          :value="symbolFilter"
          :options="symbolOptions"
          size="tiny"
          style="width: 120px"
          @update:value="
            (value: string) => {
              symbolFilter = value;
              onFilterChange();
            }
          "
        />
        <n-select
          :value="ruleFilter"
          :options="ruleOptions"
          size="tiny"
          style="width: 170px"
          @update:value="
            (value: string) => {
              ruleFilter = value;
              onFilterChange();
            }
          "
        />
        <n-select
          :value="typeFilter"
          :options="[{ label: '全部事件', value: '' }, ...eventTypeOptionList]"
          size="tiny"
          style="width: 150px"
          @update:value="
            (value: string) => {
              typeFilter = value;
              onFilterChange();
            }
          "
        />
        <n-button size="tiny" :loading="loading" @click="load(true)">刷新</n-button>
        <span class="hint num">共 {{ total }} 条 · 最早在上</span>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" :bordered="false" class="page-alert">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary @click="load(true)">重试</n-button>
      </div>
    </n-alert>

    <div class="policy-hint">信号在触发周期 K 线收盘时产生；订单在下一根执行周期开盘执行。没有多根等待窗口：下一根开盘未成交即取消，只展示取消原因。</div>

    <n-spin :show="loading && items.length === 0">
      <n-empty
        v-if="items.length === 0 && !error"
        :description="!report ? '回测报告加载中…' : isLegacyReport ? '该报告未包含状态时间线（旧版本任务）' : '暂无状态事件（任务可能仍在运行或未产生状态链）'"
        data-testid="backtest-timeline-empty"
      />

      <div v-for="group in groups" :key="group.symbol" class="symbol-group">
        <div class="symbol-head">
          <span class="symbol-name num">{{ group.symbol }}</span>
          <span class="hint num">{{ group.events.length }} 条（当前页）</span>
        </div>
        <StateEventTimeline :events="group.events" interactive meta-mode="backtest" @locate="onLocate" />
      </div>

      <div v-if="hasMore" class="load-more">
        <n-button size="small" :loading="loading" @click="load(false)">加载更多</n-button>
      </div>
    </n-spin>
  </div>
</template>

<style scoped>
.timeline-tab {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.timeline-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.chain-text {
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.policy-hint {
  padding: 8px 10px;
  border-left: 3px solid var(--accent);
  background: var(--accent-soft);
  border-radius: 4px;
  font-size: 11px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.page-alert {
  margin-bottom: 4px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.symbol-group {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
}
.symbol-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--border);
}
.symbol-name {
  font-size: 13px;
  font-weight: 600;
}
.load-more {
  display: flex;
  justify-content: center;
  padding: 6px 0;
}
</style>
