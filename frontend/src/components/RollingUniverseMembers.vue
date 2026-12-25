<script setup lang="ts">
/** 实例监控只读「跟踪名单」卡：当前生效 / 待生效 / 仅平仓 / 已移出已释放。
 *
 *  只消费 GET /api/strategies/instances/{id}/universe 的 active/exit_only/staged/
 *  released；不从订阅或空列表推导“已释放”。加载失败保留上次数据并标注过期；
 *  评估未生效时只展示当前生效/仅平仓，不展示可能失效的待生效块。
 */
import { computed, ref } from "vue";
import { NAlert, NButton, NTag } from "naive-ui";
import { DEFAULT_ROLLING_WINDOW_DAYS, type RollingUniversePolicy } from "../lib/rollingUniverse";
import {
  MONITOR_COPY,
  buildInstanceUniverseView,
  instanceEffectiveText,
  instanceUpdatedText,
  isInstanceUniverseEmpty,
  pendingTitle,
  releasedLine,
  type InstanceUniverseResponse,
} from "../lib/instanceUniverse";

const props = defineProps<{
  universe: InstanceUniverseResponse | null;
  loading: boolean;
  error: string | null;
  fallbackPolicy?: RollingUniversePolicy | null;
}>();

const emit = defineEmits<{ refresh: [] }>();

const view = computed(() => buildInstanceUniverseView(props.universe, props.fallbackPolicy ?? null));
const hasData = computed(() => props.universe !== null);
const firstLoading = computed(() => !hasData.value && (!props.error || props.loading));
const loadFailed = computed(() => !hasData.value && Boolean(props.error) && !props.loading);
const staleError = computed(() => hasData.value && Boolean(props.error));
const windowDays = computed(() => view.value.policy?.window_trading_days ?? DEFAULT_ROLLING_WINDOW_DAYS);
const effectiveText = computed(() => instanceEffectiveText(view.value));
const updatedText = computed(() => (view.value.hasCurrent ? instanceUpdatedText(view.value) : null));
const isEmpty = computed(() => isInstanceUniverseEmpty(view.value, props.universe));
const blockedDetail = computed(() => {
  const v = view.value;
  let lead = "";
  if (v.currentAsOfDay && v.currentEffectiveDay) {
    lead = `仍按 ${v.currentAsOfDay} 评估的名单运行（自 ${v.currentEffectiveDay} 起生效）。`;
  } else if (v.currentAsOfDay) {
    lead = `仍按 ${v.currentAsOfDay} 评估的名单运行。`;
  }
  return `${lead}系统将在下一交易日重新评估；恢复前不新开仓，已有持仓可按策略退出。`;
});
const releasedOpen = ref(false);
const pendingEnteredText = computed(() => (view.value.pending?.entered ?? []).join("、"));
const pendingRemovedText = computed(() => (view.value.pending?.removed ?? []).join("、"));
</script>

<template>
  <section class="ru-monitor" data-testid="instance-universe-card" aria-labelledby="instance-universe-title">
    <div class="ru-monitor-head">
      <div class="ru-monitor-heading">
        <span id="instance-universe-title" class="ru-monitor-title">{{ MONITOR_COPY.title }}</span>
        <n-tag v-if="hasData" size="tiny" :bordered="false" type="info" data-testid="instance-universe-current-tag">{{ MONITOR_COPY.currentTag }}</n-tag>
      </div>
      <div class="ru-monitor-actions">
        <span v-if="hasData && updatedText" class="ru-fresh num" data-testid="instance-universe-updated">{{ updatedText }}</span>
        <n-button size="tiny" secondary :loading="props.loading" data-testid="instance-universe-refresh" @click="emit('refresh')">{{
          MONITOR_COPY.refresh
        }}</n-button>
      </div>
    </div>

    <div v-if="firstLoading" class="ru-loading" role="status" data-testid="instance-universe-loading">
      <span class="ru-spinner" aria-hidden="true" />
      <span>{{ MONITOR_COPY.loading }}</span>
    </div>

    <div v-else-if="loadFailed" class="ru-error-block" role="alert" data-testid="instance-universe-error">
      <div class="ru-error-title">{{ MONITOR_COPY.loadError }}</div>
      <n-button size="tiny" tertiary data-testid="instance-universe-retry" @click="emit('refresh')">{{ MONITOR_COPY.retry }}</n-button>
    </div>

    <template v-else>
      <n-alert v-if="staleError" type="error" :bordered="false" class="ru-alert" data-testid="instance-universe-stale-error">
        <div class="ru-alert-row">
          <span>{{ MONITOR_COPY.loadError }} {{ MONITOR_COPY.staleHint }}</span>
          <n-button size="tiny" tertiary data-testid="instance-universe-retry" @click="emit('refresh')">{{ MONITOR_COPY.retry }}</n-button>
        </div>
      </n-alert>

      <div class="ru-monitor-summary num">
        <span v-if="effectiveText" data-testid="instance-universe-effective">{{ effectiveText }}</span>
        <span v-if="view.hasCurrent" data-testid="instance-universe-count">当前 {{ view.active.length }} 个品种</span>
      </div>

      <n-alert v-if="view.blocked" type="error" :bordered="false" class="ru-alert" data-testid="instance-universe-blocked">
        <template v-if="view.hasCurrent">
          <div class="ru-alert-title">{{ MONITOR_COPY.blockedWithCurrent }}</div>
          <div class="ru-alert-line">{{ blockedDetail }}</div>
        </template>
        <template v-else>
          <div class="ru-alert-title">{{ MONITOR_COPY.blockedNoCurrent }}</div>
        </template>
        <div v-if="view.blockedReasonText" class="ru-alert-reason">原因：{{ view.blockedReasonText }}</div>
      </n-alert>

      <section v-if="view.pending && !view.blocked" class="ru-pending" data-testid="instance-universe-pending">
        <div class="ru-sub-title">
          <span>{{ pendingTitle(view.pending.effectiveDay) }}</span>
          <n-tag size="tiny" :bordered="false" type="warning">待生效</n-tag>
        </div>
        <div v-if="view.pending.entered.length" class="ru-pending-line" data-testid="instance-universe-pending-entered">
          新纳入 {{ view.pending.entered.length }} 个：<span class="num">{{ pendingEnteredText }}</span>
        </div>
        <div v-if="view.pending.removed.length" class="ru-pending-line" data-testid="instance-universe-pending-removed">
          移出 {{ view.pending.removed.length }} 个：<span class="num">{{ pendingRemovedText }}</span
          >（移出后仅平仓）
        </div>
        <div class="ru-hint">{{ MONITOR_COPY.pendingHint }}</div>
      </section>

      <div v-if="isEmpty" class="ru-empty" data-testid="instance-universe-empty">
        <div class="ru-empty-title">{{ MONITOR_COPY.emptyTitle }}</div>
        <div class="ru-hint">{{ MONITOR_COPY.emptyHint }}</div>
      </div>

      <section v-if="view.active.length" class="ru-members" data-testid="instance-universe-active">
        <div class="ru-sub-title">当前生效成员</div>
        <div class="ru-table-wrap">
          <table class="ru-table" data-testid="instance-universe-active-table">
            <thead>
              <tr>
                <th scope="col">品种</th>
                <th scope="col">准入分组</th>
                <th scope="col" class="ru-num-col">最近 {{ windowDays }} 个交易日日均成交额（亿元）</th>
                <th scope="col">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="member in view.active" :key="member.symbol" :data-testid="`instance-universe-active-${member.symbol}`">
                <td>
                  <span class="ru-symbol num">{{ member.symbol }}</span>
                  <span v-if="member.name" class="ru-name">{{ member.name }}</span>
                </td>
                <td>{{ member.groupLabel }}</td>
                <td class="num ru-num-col">{{ member.avgTurnoverYi ?? "金额未记录" }}</td>
                <td>
                  <n-tag size="tiny" :bordered="false" type="info">{{ MONITOR_COPY.activeTag }}</n-tag>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="view.exitOnly.length" class="ru-exit-only" data-testid="instance-universe-exit-only">
        <div class="ru-sub-title">
          <n-tag size="tiny" :bordered="false" type="warning">{{ MONITOR_COPY.exitOnlyTag }}</n-tag>
          <span>{{ MONITOR_COPY.exitOnlyTitle }}</span>
        </div>
        <div class="ru-exit-desc">{{ MONITOR_COPY.exitOnlyHint }}</div>
        <div class="ru-table-wrap">
          <table class="ru-table" data-testid="instance-universe-exit-only-table">
            <thead>
              <tr>
                <th scope="col">品种</th>
                <th scope="col">准入分组</th>
                <th scope="col" class="ru-num-col">最近 {{ windowDays }} 个交易日日均成交额（亿元）</th>
                <th scope="col">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="member in view.exitOnly" :key="member.symbol" :data-testid="`instance-universe-exit-only-${member.symbol}`">
                <td>
                  <span class="ru-symbol num">{{ member.symbol }}</span>
                  <span v-if="member.name" class="ru-name">{{ member.name }}</span>
                </td>
                <td>{{ member.groupLabel }}</td>
                <td class="num ru-num-col">{{ member.avgTurnoverYi ?? "金额未记录" }}</td>
                <td>
                  <n-tag size="tiny" :bordered="false" type="warning">{{ MONITOR_COPY.exitOnlyTag }}</n-tag>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="ru-exit-progress" data-testid="instance-universe-exit-progress">{{ MONITOR_COPY.exitOnlyProgress }}</div>
        <div
          v-for="member in view.exitOnly"
          :key="`reason-${member.symbol}`"
          class="ru-exit-reason"
          :data-testid="`instance-universe-exit-reason-${member.symbol}`"
        >
          <span class="num">{{ member.symbol }}</span>：{{ member.reasonText }}
        </div>
      </section>

      <section v-if="view.released.length" class="ru-released" data-testid="instance-universe-released">
        <button
          type="button"
          class="ru-released-toggle"
          :aria-expanded="releasedOpen"
          data-testid="instance-universe-released-toggle"
          @click="releasedOpen = !releasedOpen"
        >
          <span>{{ MONITOR_COPY.releasedTitle }}（{{ view.released.length }}）</span>
          <span class="ru-toggle-text">{{ releasedOpen ? "收起" : "展开" }}</span>
        </button>
        <ul v-if="releasedOpen" class="ru-released-list" data-testid="instance-universe-released-list">
          <li v-for="member in view.released" :key="member.symbol" :data-testid="`instance-universe-released-${member.symbol}`">
            <span class="ru-symbol num">{{ member.symbol }}</span>
            <span> · {{ releasedLine(member) }}</span>
          </li>
        </ul>
      </section>
    </template>
  </section>
</template>

<style scoped>
.ru-monitor {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  margin: 8px 0 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
  min-width: 0;
}
.ru-monitor-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ru-monitor-heading {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ru-monitor-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-monitor-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ru-fresh {
  font-size: 11px;
  color: var(--text-tertiary);
}
.ru-loading {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.ru-spinner {
  width: 12px;
  height: 12px;
  border: 2px solid var(--border);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: ru-spin 0.8s linear infinite;
}
@keyframes ru-spin {
  to {
    transform: rotate(360deg);
  }
}
.ru-error-block {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  padding: 4px 0;
}
.ru-error-title {
  font-size: 12px;
  color: var(--error);
}
.ru-alert {
  margin: 0;
}
.ru-alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ru-alert-title {
  font-size: 12px;
  font-weight: 600;
  line-height: 1.6;
}
.ru-alert-line {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.6;
}
.ru-alert-reason {
  margin-top: 2px;
  font-size: 11px;
  line-height: 1.5;
  opacity: 0.85;
}
.ru-monitor-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.ru-sub-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-hint {
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
  word-break: break-word;
}
.ru-pending {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--bg-surface);
}
.ru-pending-line {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  word-break: break-word;
}
.ru-empty {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 0;
}
.ru-empty-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-members,
.ru-exit-only,
.ru-released {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}
.ru-table {
  min-width: 560px;
}
.ru-table th,
.ru-table td {
  padding: 5px 6px;
}
.ru-exit-desc {
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-secondary);
  word-break: break-word;
}
.ru-exit-progress {
  font-size: 11px;
  color: var(--warn);
}
.ru-exit-reason {
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
  word-break: break-word;
}
.ru-released-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  align-self: flex-start;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
}
.ru-released-toggle:hover,
.ru-released-toggle:focus-visible {
  color: var(--accent);
  outline: none;
  text-decoration: underline;
}
.ru-toggle-text {
  color: var(--text-tertiary);
  font-size: 11px;
}
.ru-released-list {
  margin: 0;
  padding: 0 0 0 16px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-secondary);
}
@media (max-width: 760px) {
  .ru-monitor {
    padding: 8px 10px;
  }
  .ru-monitor-head {
    align-items: flex-start;
  }
}
</style>
