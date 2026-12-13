<script setup lang="ts">
/** 状态事件时间线：回测状态 tab 与实盘实例监控抽屉共用。
 *
 *  - 只搬展示，不拉数据、不推断成交/等待根数；排序由调用方决定（实盘最新在上、回测最早在上）；
 *  - `interactive` 时条目可点击/回车定位（回测 tab 用来切 K 线）；默认只读；
 *  - meta 维度按 `metaMode` 区分：backtest 展示执行链（周期/状态机/意图/取消），live 展示品种。
 */
import { NTag } from "naive-ui";
import type { StrategyStateEvent } from "../api/strategies";
import {
  categoryTagType,
  eventCategory,
  eventLabel,
  eventSummary,
  eventTimeText,
  machineStateLabel,
} from "../lib/instance_monitor";

const props = withDefaults(
  defineProps<{
    events: StrategyStateEvent[];
    interactive?: boolean;
    metaMode?: "backtest" | "live";
  }>(),
  { interactive: false, metaMode: "live" },
);

const emit = defineEmits<{ locate: [event: StrategyStateEvent] }>();

function onLocate(event: StrategyStateEvent): void {
  if (props.interactive) emit("locate", event);
}
</script>

<template>
  <div class="timeline">
    <div
      v-for="event in events"
      :key="event.seq"
      class="timeline-item"
      :class="{ interactive }"
      :role="interactive ? 'button' : undefined"
      :tabindex="interactive ? 0 : undefined"
      :title="interactive && event.symbol ? '在 K 线中定位该事件' : undefined"
      @click="onLocate(event)"
      @keydown.enter="onLocate(event)"
    >
      <div class="timeline-marker" />
      <div class="timeline-body">
        <div class="timeline-top">
          <n-tag size="tiny" :bordered="false" :type="categoryTagType(eventCategory(event.event_type))">
            {{ eventCategory(event.event_type) }}
          </n-tag>
          <span class="event-name">{{ eventLabel(event.event_type) }}</span>
          <span class="event-time num">{{ eventTimeText(event) }}</span>
        </div>
        <div class="event-summary">{{ eventSummary(event) }}</div>
        <div class="event-meta num">
          <span>#{{ event.seq }}</span>
          <span v-if="metaMode === 'live' && event.symbol">品种 {{ event.symbol }}</span>
          <span v-if="event.rule_id">规则 {{ event.rule_id }}</span>
          <span v-if="metaMode === 'backtest' && event.timeframe">周期 {{ event.timeframe }}</span>
          <span v-if="metaMode === 'backtest' && event.machine_state">
            状态机 {{ machineStateLabel(event.machine_state) }}
          </span>
          <span v-if="event.phase">阶段 {{ event.phase }}</span>
          <span v-if="event.intent_id">意图 {{ event.intent_id }}</span>
          <span v-if="metaMode === 'backtest' && event.intent_status">意图状态 {{ event.intent_status }}</span>
          <span v-if="metaMode === 'backtest' && typeof event.payload.cancel_reason === 'string'">
            取消 {{ event.payload.cancel_reason }}
          </span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.timeline {
  display: flex;
  flex-direction: column;
}
.timeline-item {
  display: flex;
  gap: 8px;
  padding: 8px 0;
  border-bottom: 1px solid var(--border);
}
.timeline-item.interactive {
  cursor: pointer;
}
.timeline-item.interactive:last-child {
  border-bottom: none;
}
.timeline-item.interactive:hover {
  background: var(--bg-hover);
}
.timeline-marker {
  width: 6px;
  height: 6px;
  margin-top: 6px;
  border-radius: 50%;
  background: var(--accent);
  flex-shrink: 0;
}
.timeline-body {
  min-width: 0;
  flex: 1;
}
.timeline-top {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.event-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.event-time {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.event-summary {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-word;
}
.event-meta {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
</style>
