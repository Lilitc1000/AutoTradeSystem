<script setup lang="ts">
/** 参考名单卡：展示 POST /api/universe/preview 的试算结果。
 *
 *  不直连 API：preview/loading/error/dirty/expired 由向导草稿注入，刷新通过 emit。
 *  状态口径：加载/就绪/合法空/条件已修改（旧结果）/过期/失败（含保留旧结果）/
 *  尚未生成；任何不可用状态都不把旧数据当最新，也不用 0 个品种冒充空名单。
 */
import { computed, ref } from "vue";
import { NAlert, NButton, NTag } from "naive-ui";
import {
  DEFAULT_ROLLING_WINDOW_DAYS,
  PREVIEW_COPY,
  memberGroupLabel,
  previewExclusions,
  previewExpiredTitle,
  previewMemberTurnover,
  previewMembers,
  previewMetaLine,
  previewSummaryText,
  previewTurnoverHeader,
  previewWindowDays,
  rollingPreviewState,
  type RollingPreviewError,
  type RollingPreviewResponse,
} from "../lib/rollingUniverse";

const props = defineProps<{
  preview: RollingPreviewResponse | null;
  loading: boolean;
  error: RollingPreviewError | null;
  dirty: boolean;
  expired: boolean;
  windowDays?: number;
}>();

const emit = defineEmits<{ refresh: [] }>();

const exclusionsOpen = ref(false);
const state = computed(() =>
  rollingPreviewState({
    preview: props.preview,
    loading: props.loading,
    error: props.error,
    dirty: props.dirty,
    expired: props.expired,
  }),
);
const metaLine = computed(() => previewMetaLine(props.preview));
const members = computed(() => previewMembers(props.preview));
const exclusions = computed(() => previewExclusions(props.preview));
const windowDays = computed(() => previewWindowDays(props.preview, props.windowDays ?? DEFAULT_ROLLING_WINDOW_DAYS));
const summaryText = computed(() => (props.preview ? previewSummaryText(props.preview, props.windowDays ?? DEFAULT_ROLLING_WINDOW_DAYS) : ""));
const showSkeleton = computed(() => state.value === "loading");
const showError = computed(() => state.value === "error" || state.value === "error_stale");
const showNotReady = computed(() => state.value === "not_ready");
const showExpired = computed(() => state.value === "expired");
const showDirty = computed(() => props.dirty && Boolean(props.preview));
const showOldResult = computed(() => props.preview !== null && ["ready", "empty", "dirty", "expired", "refreshing", "error_stale"].includes(state.value));
const showStaleResultLabel = computed(() => state.value === "error_stale");
const showOldSummary = computed(() => showOldResult.value && !showStaleResultLabel.value && members.value.length > 0);
const showEmpty = computed(() => showOldResult.value && members.value.length === 0);
const showTable = computed(() => showOldResult.value && members.value.length > 0);
</script>

<template>
  <section class="ru-preview" data-testid="rolling-universe-preview" :aria-busy="props.loading" aria-labelledby="rolling-preview-title">
    <div class="ru-preview-head">
      <div class="ru-preview-heading">
        <span id="rolling-preview-title" class="ru-preview-title">{{ PREVIEW_COPY.title }}</span>
        <n-tag size="tiny" :bordered="false" type="default" data-testid="rolling-preview-trial-tag">{{ PREVIEW_COPY.trialTag }}</n-tag>
        <span v-if="metaLine" class="ru-meta num" data-testid="rolling-preview-meta">{{ metaLine }}</span>
      </div>
      <n-button size="tiny" secondary :loading="props.loading" :disabled="props.loading" data-testid="rolling-preview-refresh" @click="emit('refresh')">
        {{ PREVIEW_COPY.refresh }}
      </n-button>
    </div>

    <div class="ru-preview-body" aria-live="polite" data-testid="rolling-preview-status">
      <div v-if="showSkeleton" class="ru-skeleton" role="status" data-testid="rolling-preview-loading">
        <div class="ru-skeleton-line" />
        <div class="ru-skeleton-line short" />
        <div class="ru-skeleton-line" />
        <div class="ru-skeleton-text">{{ PREVIEW_COPY.computing }}</div>
      </div>

      <div v-if="showError" class="ru-state ru-state-error" role="alert" data-testid="rolling-preview-error">
        <div class="ru-state-title">{{ PREVIEW_COPY.errorTitle }}</div>
        <div class="ru-state-hint">{{ PREVIEW_COPY.errorHint }}</div>
        <n-button size="tiny" tertiary :loading="props.loading" data-testid="rolling-preview-retry" @click="emit('refresh')">{{ PREVIEW_COPY.retry }}</n-button>
      </div>

      <div v-if="showNotReady" class="ru-state" data-testid="rolling-preview-not-ready">
        <div class="ru-state-title">{{ PREVIEW_COPY.notReadyTitle }}</div>
        <div class="ru-state-hint">{{ PREVIEW_COPY.notReadyHint }}</div>
      </div>

      <n-alert v-if="showDirty" type="warning" :bordered="false" class="ru-notice" data-testid="rolling-preview-dirty">{{ PREVIEW_COPY.dirty }}</n-alert>

      <n-alert v-if="showExpired" type="warning" :bordered="false" class="ru-notice" data-testid="rolling-preview-expired">
        <template v-if="props.preview">{{ previewExpiredTitle(props.preview) }}{{ PREVIEW_COPY.expiredHint }}</template>
      </n-alert>

      <div v-if="showStaleResultLabel" class="ru-state-hint" data-testid="rolling-preview-stale-label">{{ PREVIEW_COPY.staleResult }}</div>

      <template v-if="showOldResult">
        <div v-if="showOldSummary" class="ru-summary" data-testid="rolling-preview-summary">{{ summaryText }}</div>

        <div v-if="showEmpty" class="ru-state" data-testid="rolling-preview-empty">
          <div class="ru-state-title">{{ PREVIEW_COPY.emptyTitle }}</div>
          <div class="ru-state-hint">{{ PREVIEW_COPY.emptyHint }}</div>
        </div>

        <template v-if="showTable">
          <div class="ru-table-wrap">
            <table class="ru-table" data-testid="rolling-preview-table">
              <thead>
                <tr>
                  <th scope="col">品种（代码 · 名称）</th>
                  <th scope="col">准入分组</th>
                  <th scope="col" class="ru-num-col">{{ previewTurnoverHeader(windowDays) }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="member in members" :key="member.symbol" :data-testid="`rolling-preview-member-${member.symbol}`">
                  <td>
                    <span class="ru-symbol num">{{ member.symbol }}</span>
                    <span v-if="member.name" class="ru-name">{{ member.name }}</span>
                  </td>
                  <td>{{ memberGroupLabel(member.group, member.group_label) }}</td>
                  <td class="num ru-num-col">{{ previewMemberTurnover(props.preview, member) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="ru-mobile-list" data-testid="rolling-preview-mobile-list">
            <div v-for="member in members" :key="member.symbol" class="ru-mobile-row">
              <div class="ru-mobile-line">
                <span class="ru-symbol num">{{ member.symbol }}</span>
                <span v-if="member.name" class="ru-name">{{ member.name }}</span>
                <n-tag size="tiny" :bordered="false">{{ memberGroupLabel(member.group, member.group_label) }}</n-tag>
              </div>
              <div class="ru-mobile-line ru-mobile-turnover">
                <span>最近 {{ windowDays }} 个交易日日均成交额</span>
                <span class="num">{{ previewMemberTurnover(props.preview, member) }} 亿元</span>
              </div>
            </div>
          </div>
        </template>

        <div v-if="exclusions.length" class="ru-exclusions">
          <button
            type="button"
            class="ru-exclusions-toggle"
            :aria-expanded="exclusionsOpen"
            data-testid="rolling-preview-exclusions-toggle"
            @click="exclusionsOpen = !exclusionsOpen"
          >
            <span>{{ PREVIEW_COPY.excludedTitle }}（{{ exclusions.length }}）</span>
            <span class="ru-toggle-text">{{ exclusionsOpen ? "收起" : "展开" }}</span>
          </button>
          <ul v-if="exclusionsOpen" class="ru-exclusions-list" data-testid="rolling-preview-exclusions">
            <li v-for="item in exclusions" :key="item.symbol" :data-testid="`rolling-preview-exclusion-${item.symbol}`">
              <span class="num">{{ item.symbol }}</span>
              <span v-if="item.name"> {{ item.name }}</span>
              <span class="ru-excl-reason"> · 数据不足</span>
            </li>
          </ul>
        </div>
      </template>
    </div>
  </section>
</template>

<style scoped>
.ru-preview {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
  min-width: 0;
}
.ru-preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ru-preview-heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.ru-preview-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.ru-preview-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}
.ru-skeleton {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 4px 0;
}
.ru-skeleton-line {
  height: 12px;
  border-radius: 4px;
  background: var(--border);
  opacity: 0.55;
}
.ru-skeleton-line.short {
  width: 58%;
}
.ru-skeleton-text {
  font-size: 12px;
  color: var(--text-tertiary);
}
.ru-state {
  display: flex;
  flex-direction: column;
  gap: 5px;
  align-items: flex-start;
  padding: 6px 0;
}
.ru-state-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-state-hint {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.ru-state-error .ru-state-title {
  color: var(--error);
}
.ru-summary {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.ru-notice {
  margin: 0;
}
.ru-mobile-list {
  display: none;
  flex-direction: column;
  gap: 8px;
}
.ru-mobile-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.ru-mobile-row:last-child {
  border-bottom: none;
  padding-bottom: 0;
}
.ru-mobile-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  line-height: 1.5;
}
.ru-mobile-turnover {
  justify-content: space-between;
  color: var(--text-secondary);
}
.ru-exclusions {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ru-exclusions-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  cursor: pointer;
}
.ru-exclusions-toggle:hover,
.ru-exclusions-toggle:focus-visible {
  color: var(--accent);
  outline: none;
  text-decoration: underline;
}
.ru-toggle-text {
  color: var(--text-tertiary);
  font-size: 11px;
}
.ru-exclusions-list {
  margin: 0;
  padding: 0 0 0 16px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.7;
}
.ru-excl-reason {
  color: var(--warn);
}
@media (max-width: 760px) {
  .ru-table-wrap {
    display: none;
  }
  .ru-mobile-list {
    display: flex;
  }
  .ru-preview-head {
    align-items: flex-start;
  }
  .ru-preview-body {
    gap: 10px;
  }
}
</style>
