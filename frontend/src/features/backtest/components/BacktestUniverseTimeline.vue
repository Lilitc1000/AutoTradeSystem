<script setup lang="ts">
/** 回测详情「跟踪名单」逐日区块：回测区间内按历史数据逐日重建的名单与调整。
 *
 *  只消费后端逐日名单（经 lib/backtestUniverse 规整），不把客户端当前条件试算当回测输入；
 *  默认只列有调整的交易日，可关开关看全部；零成员日显式说明，区间始终为空时给整体空态；
 *  旧任务/自动报告未记录逐日名单显式“不适用（历史任务未记录）”，不补造也不显示空表。
 */
import { computed, ref } from "vue";
import { NButton, NCheckbox, NTag } from "naive-ui";
import type { BacktestRunSummary } from "../../../api/backtest";
import {
  TIMELINE_COPY,
  timelineAllEmpty,
  timelineDisplayDays,
  timelineHasAdjustment,
  type BacktestUniverseDay,
  type BacktestUniverseTimeline,
} from "../../../lib/backtestUniverse";

const props = defineProps<{
  run: BacktestRunSummary;
  timeline: BacktestUniverseTimeline | null;
  loading: boolean;
  error: string | null;
  notApplicable: boolean;
}>();

const emit = defineEmits<{ retry: [] }>();

const onlyAdjusted = ref(true);
const expanded = ref<Record<string, boolean>>({});

const status = computed(() => String(props.run.status ?? ""));
const pending = computed(() => status.value === "PENDING" || status.value === "RUNNING");
const failed = computed(() => status.value === "FAILED");
const hasTimeline = computed(() => Boolean(props.timeline?.ready));
const showLoading = computed(() => props.loading && !hasTimeline.value);
const showError = computed(() => !props.loading && !hasTimeline.value && Boolean(props.error));
const showPending = computed(() => !hasTimeline.value && !showLoading.value && !showError.value && pending.value);
const showFailed = computed(() => !hasTimeline.value && !showLoading.value && !showError.value && !showPending.value && failed.value);
const showNotApplicable = computed(
  () => !hasTimeline.value && !showLoading.value && !showError.value && !showPending.value && !showFailed.value && props.notApplicable,
);
const allEmpty = computed(() => timelineAllEmpty(props.timeline));
const hasAdjustment = computed(() => timelineHasAdjustment(props.timeline));
const showTable = computed(() => hasTimeline.value && !allEmpty.value);
const displayDays = computed(() => timelineDisplayDays(props.timeline, onlyAdjusted.value));
const showNoChanges = computed(() => showTable.value && onlyAdjusted.value && displayDays.value.length === 0 && !hasAdjustment.value);
const showFilteredEmpty = computed(() => showTable.value && onlyAdjusted.value && displayDays.value.length === 0 && hasAdjustment.value);
const showDays = computed(() => displayDays.value.length > 0 && !showNoChanges.value);

function dayKey(day: BacktestUniverseDay, index: number): string {
  return day.effectiveDay ?? `index-${index + 1}`;
}

function isExpanded(day: BacktestUniverseDay, index: number): boolean {
  return Boolean(expanded.value[dayKey(day, index)]);
}

function toggleDay(day: BacktestUniverseDay, index: number): void {
  const key = dayKey(day, index);
  expanded.value = { ...expanded.value, [key]: !expanded.value[key] };
}
</script>

<template>
  <section class="bt-timeline" data-testid="backtest-universe-timeline" aria-labelledby="bt-universe-title">
    <div class="bt-head">
      <div class="bt-head-left">
        <span id="bt-universe-title" class="bt-title">{{ TIMELINE_COPY.title }}</span>
        <span class="bt-desc">{{ TIMELINE_COPY.description }}</span>
      </div>
      <n-checkbox v-if="showTable && !allEmpty" v-model:checked="onlyAdjusted" size="small" data-testid="backtest-universe-only-adjusted">
        {{ TIMELINE_COPY.onlyAdjusted }}
      </n-checkbox>
    </div>

    <div v-if="showLoading" class="bt-state" role="status" data-testid="backtest-universe-loading">
      <span class="bt-spinner" aria-hidden="true" />
      <span>{{ TIMELINE_COPY.loading }}</span>
    </div>

    <div v-else-if="showError" class="bt-state bt-state-error" role="alert" data-testid="backtest-universe-error">
      <span>{{ TIMELINE_COPY.loadError }}</span>
      <n-button size="tiny" tertiary data-testid="backtest-universe-retry" @click="emit('retry')">{{ TIMELINE_COPY.retry }}</n-button>
    </div>

    <div v-else-if="showPending" class="bt-state" data-testid="backtest-universe-pending">{{ TIMELINE_COPY.pending }}</div>

    <div v-else-if="showFailed" class="bt-state" data-testid="backtest-universe-failed">{{ TIMELINE_COPY.failed }}</div>

    <div v-else-if="showNotApplicable" class="bt-state" data-testid="backtest-universe-not-applicable">{{ TIMELINE_COPY.notApplicable }}</div>

    <div v-else-if="allEmpty" class="bt-state bt-state-empty" data-testid="backtest-universe-all-empty">{{ TIMELINE_COPY.allEmpty }}</div>

    <div v-else-if="showNoChanges" class="bt-state" data-testid="backtest-universe-no-changes">
      <div>{{ TIMELINE_COPY.noChanges }}</div>
      <div class="bt-state-hint">{{ TIMELINE_COPY.noChangesHint }}</div>
    </div>

    <div v-else-if="showFilteredEmpty" class="bt-state" data-testid="backtest-universe-filtered-empty">{{ TIMELINE_COPY.noChanges }}</div>

    <template v-else-if="showTable && showDays">
      <div class="bt-table-wrap">
        <table class="bt-table" data-testid="backtest-universe-table">
          <thead>
            <tr>
              <th scope="col">{{ TIMELINE_COPY.colEffective }}</th>
              <th scope="col">{{ TIMELINE_COPY.colAsOf }}</th>
              <th scope="col" class="bt-num">{{ TIMELINE_COPY.colCount }}</th>
              <th scope="col">{{ TIMELINE_COPY.colEntered }}</th>
              <th scope="col">{{ TIMELINE_COPY.colRemoved }}</th>
              <th scope="col">{{ TIMELINE_COPY.colMembers }}</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="(day, index) in displayDays" :key="dayKey(day, index)">
              <tr class="bt-day-row" :class="{ 'is-flagged': day.blocked || day.degraded }" :data-testid="`backtest-universe-day-${dayKey(day, index)}`">
                <td class="num">{{ day.effectiveDay ?? "未记录" }}</td>
                <td class="num">{{ day.asOfDay ?? "未记录" }}</td>
                <td class="num bt-num">{{ day.members.length }}</td>
                <td class="bt-change-cell">
                  <template v-if="day.entered.length">
                    <span v-for="symbol in day.entered" :key="symbol" class="bt-chip num">{{ symbol }}</span>
                  </template>
                  <span v-else class="bt-muted">{{ TIMELINE_COPY.emptyCell }}</span>
                </td>
                <td class="bt-change-cell">
                  <template v-if="day.removed.length">
                    <span v-for="symbol in day.removed" :key="symbol" class="bt-chip bt-chip-exit">
                      <span class="num">{{ symbol }}</span>{{ TIMELINE_COPY.exitOnlySuffix }}
                    </span>
                  </template>
                  <span v-else class="bt-muted">{{ TIMELINE_COPY.emptyCell }}</span>
                </td>
                <td>
                  <button
                    v-if="day.members.length"
                    type="button"
                    class="bt-toggle"
                    :aria-expanded="isExpanded(day, index)"
                    :aria-controls="`bt-members-${dayKey(day, index)}`"
                    :data-testid="`backtest-universe-toggle-${dayKey(day, index)}`"
                    @click="toggleDay(day, index)"
                  >
                    {{ isExpanded(day, index) ? TIMELINE_COPY.hideMembers : TIMELINE_COPY.viewMembers }}（{{ day.members.length }} 个）
                  </button>
                  <span v-else class="bt-muted">0 个</span>
                </td>
              </tr>
              <tr v-if="day.blocked || day.degraded || day.reasonText || day.members.length === 0" class="bt-note-row">
                <td colspan="6">
                  <div class="bt-notes">
                    <n-tag v-if="day.blocked" size="tiny" :bordered="false" type="error">{{ TIMELINE_COPY.blockedTag }}</n-tag>
                    <n-tag v-if="day.degraded" size="tiny" :bordered="false" type="warning">{{ TIMELINE_COPY.degradedTag }}</n-tag>
                    <span v-if="day.reasonText" class="bt-note-text">原因：{{ day.reasonText }}</span>
                    <span v-if="day.members.length === 0" class="bt-zero" :data-testid="`backtest-universe-zero-${dayKey(day, index)}`">{{
                      TIMELINE_COPY.zeroDay
                    }}</span>
                    <span v-if="day.blocked" class="bt-note-text">{{ TIMELINE_COPY.blockedNote }}</span>
                    <span v-else-if="day.degraded" class="bt-note-text">{{ TIMELINE_COPY.degradedNote }}</span>
                  </div>
                </td>
              </tr>
              <tr
                v-if="day.members.length && isExpanded(day, index)"
                :id="`bt-members-${dayKey(day, index)}`"
                class="bt-members-row"
                :data-testid="`backtest-universe-members-${dayKey(day, index)}`"
              >
                <td colspan="6">
                  <div class="bt-members-wrap">
                    <table class="bt-members-table">
                      <thead>
                        <tr>
                          <th scope="col">{{ TIMELINE_COPY.memberSymbol }}</th>
                          <th scope="col">{{ TIMELINE_COPY.memberGroup }}</th>
                          <th scope="col" class="bt-num">{{ TIMELINE_COPY.memberTurnover }}</th>
                        </tr>
                      </thead>
                      <tbody>
                        <tr v-for="member in day.members" :key="member.symbol">
                          <td>
                            <span class="bt-symbol num">{{ member.symbol }}</span>
                            <span v-if="member.name" class="bt-name">{{ member.name }}</span>
                          </td>
                          <td>{{ member.groupLabel }}</td>
                          <td class="num bt-num">{{ member.avgTurnoverYi ?? "金额未记录" }}</td>
                        </tr>
                      </tbody>
                    </table>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
      <div
        v-if="(props.timeline?.blockedDays.length ?? 0) > 0 || (props.timeline?.degradedDays.length ?? 0) > 0"
        class="bt-day-alert"
        data-testid="backtest-universe-degraded-note"
      >
        存在评估未生效或数据不足的交易日：已按“不开新仓/沿用上一份名单”口径展示。
      </div>
      <div class="bt-foot-hint">{{ TIMELINE_COPY.exitOnlyNote }}</div>
    </template>
  </section>
</template>

<style scoped>
.bt-timeline {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 14px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
  min-width: 0;
}
.bt-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px 14px;
  flex-wrap: wrap;
}
.bt-head-left {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.bt-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.bt-desc {
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
  word-break: break-word;
}
.bt-state {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 6px 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.bt-state-error {
  color: var(--error);
}
.bt-state-empty {
  font-weight: 600;
  color: var(--text-primary);
}
.bt-state-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.bt-spinner {
  width: 12px;
  height: 12px;
  border: 2px solid var(--border);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: bt-spin 0.8s linear infinite;
}
@keyframes bt-spin {
  to {
    transform: rotate(360deg);
  }
}
.bt-table-wrap {
  width: 100%;
  overflow-x: auto;
}
.bt-table {
  width: 100%;
  min-width: 760px;
  border-collapse: collapse;
  font-size: 12px;
}
.bt-table th,
.bt-table td {
  padding: 6px 6px;
  text-align: left;
  vertical-align: top;
  border-bottom: 1px solid var(--border);
}
.bt-table th {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-tertiary);
  white-space: nowrap;
}
.bt-num {
  text-align: right;
  white-space: nowrap;
}
.bt-day-row.is-flagged td {
  background: var(--accent-soft);
}
.bt-change-cell {
  word-break: break-word;
}
.bt-chip {
  display: inline-block;
  margin: 0 4px 2px 0;
  padding: 0 5px;
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-secondary);
  white-space: nowrap;
}
.bt-chip-exit {
  border-color: var(--warn);
  color: var(--warn);
}
.bt-muted {
  color: var(--text-tertiary);
}
.bt-toggle {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--accent);
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
}
.bt-toggle:hover,
.bt-toggle:focus-visible {
  text-decoration: underline;
  outline: none;
}
.bt-note-row td {
  padding-top: 0;
  border-bottom: 1px solid var(--border);
}
.bt-notes {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.bt-zero {
  color: var(--warn);
  font-weight: 600;
}
.bt-note-text {
  color: var(--text-tertiary);
}
.bt-members-row td {
  padding: 8px 10px 10px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
}
.bt-members-wrap {
  overflow-x: auto;
}
.bt-members-table {
  width: 100%;
  min-width: 520px;
  border-collapse: collapse;
  font-size: 12px;
}
.bt-members-table th,
.bt-members-table td {
  padding: 4px 6px;
  text-align: left;
  border-bottom: 1px solid var(--border);
}
.bt-members-table th {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-tertiary);
}
.bt-members-table tbody tr:last-child td {
  border-bottom: none;
}
.bt-symbol {
  font-weight: 600;
  color: var(--text-primary);
}
.bt-name {
  margin-left: 6px;
  color: var(--text-secondary);
}
.bt-day-alert {
  font-size: 11px;
  line-height: 1.6;
  color: var(--warn);
}
.bt-foot-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
@media (max-width: 760px) {
  .bt-timeline {
    padding: 10px 10px;
  }
  .bt-head {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
