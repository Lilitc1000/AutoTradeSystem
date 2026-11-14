<script setup lang="ts">
/** 对账状态卡（只读）：展示 `GET /api/trading/reconciliation` 的可观测结果。
 *
 *  设计约束：
 *  - 只读看板，不提供“强制放行/忽略差异/跳过对账”按钮；fail-closed 判定只在后端；
 *  - 三态显式：首次加载 / 无记录 / 加载失败（带重试）；刷新失败但已有旧数据时
 *    保留旧数据并标注“可能是上次成功数据”（V13）；
 *  - 顶部聚合指标 + 按账号明细（聚合响应 accounts map），账号名由页面传入，
 *    界面不暴露内部账号 id（V18）；
 *  - 旧后端响应缺新字段时一律 "--"/0 兜底，不猜“正常”。
 *
 *  数据与请求由页面（AccountsView）编排，组件不 import store / 不自行拉取。
 */
import { computed } from "vue";
import { NAlert, NButton, NCard, NEmpty, NSpin, NTag } from "naive-ui";
import type { ReconciliationView } from "../api/reconciliation";
import { errorText } from "../lib/errors";
import {
  reconcileAccountName,
  reconcileBackfill,
  reconcileDiffCount,
  reconcileFailureHint,
  reconcileFailureLabel,
  reconcileRetryCount,
  reconcileRows,
  reconcileState,
  reconcileStateLabel,
  reconcileStateTagType,
  reconcileTimeLabel,
} from "../lib/reconciliation";

const props = withDefaults(
  defineProps<{
    status: ReconciliationView | null;
    loading?: boolean;
    error?: string | null;
    /** 账号 id → 显示名；名称表未加载完成/失败时不得断言“已删除账号”，
     *  只有 `accountNamesLoaded=true` 且 id 确实缺失才显示“已删除账号”；
     *  无 id 才是“未知账号”。 */
    accountNames?: Record<number, string>;
    /** 账号名称表是否已成功加载（页面传入；列表未就绪时 false）。 */
    accountNamesLoaded?: boolean;
    /** 当前作用域说明（本人 / 只读查看某用户），由页面提供，组件不猜。 */
    scopeLabel?: string;
  }>(),
  {
    loading: false,
    error: null,
    accountNames: () => ({}),
    accountNamesLoaded: false,
    scopeLabel: "",
  },
);

const emit = defineEmits<{
  refresh: [];
}>();

const state = computed(() => reconcileState(props.status));
const stateLabel = computed(() => reconcileStateLabel(state.value));
const stateTagType = computed(() => reconcileStateTagType(state.value));
const failureLabel = computed(() => reconcileFailureLabel(props.status));
const failureHint = computed(() => reconcileFailureHint(props.status));
const diffCount = computed(() => reconcileDiffCount(props.status));
const retryCount = computed(() => reconcileRetryCount(props.status));
const backfill = computed(() => reconcileBackfill(props.status));

const hintType = computed<"error" | "warning" | "info">(() => {
  if (state.value === "error") return "error";
  if (state.value === "degraded") return "warning";
  return "info";
});

/** 明细行：状态与文案在脚本里算好，模板只负责排版。 */
const details = computed(() =>
  reconcileRows(props.status).map((row, index) => {
    const rowState = reconcileState(row.status);
    return {
      key: `${row.accountId ?? "unknown"}-${index}`,
      name: reconcileAccountName(
        row.accountId,
        props.accountNames,
        props.accountNamesLoaded,
      ),
      hasData: row.status !== null,
      stateLabel: reconcileStateLabel(rowState),
      tagType: reconcileStateTagType(rowState),
      failureLabel:
        reconcileFailureLabel(row.status) ?? (row.status === null ? "暂无对账记录" : "--"),
      retryCount: reconcileRetryCount(row.status),
      backfill: reconcileBackfill(row.status),
      lastSuccess: reconcileTimeLabel(row.status?.last_success_at),
    };
  }),
);
</script>

<template>
  <n-card size="small" class="reconciliation-card" data-testid="reconciliation-card">
    <template #header>
      <span>对账状态</span>
      <span v-if="scopeLabel" class="recon-scope" data-testid="reconciliation-scope">
        {{ scopeLabel }}
      </span>
    </template>
    <template #header-extra>
      <n-button
        size="tiny"
        tertiary
        :loading="loading"
        data-testid="reconciliation-refresh"
        @click="emit('refresh')"
      >
        刷新
      </n-button>
    </template>

    <n-alert
      v-if="error"
      type="error"
      :bordered="false"
      :show-icon="false"
      data-testid="reconciliation-error"
    >
      <div class="recon-error-row">
        <span>
          对账状态加载失败：{{ errorText(error) }}
          <template v-if="status">（当前展示的可能是上次成功数据）</template>
        </span>
        <n-button
          size="tiny"
          tertiary
          type="primary"
          data-testid="reconciliation-retry"
          @click="emit('refresh')"
        >
          重试
        </n-button>
      </div>
    </n-alert>

    <div
      v-if="loading && !status"
      class="recon-loading"
      data-testid="reconciliation-loading"
    >
      <n-spin size="small" />
      <span class="text-tertiary">对账状态加载中…</span>
    </div>
    <n-empty
      v-else-if="!status && !error"
      description="暂无对账记录"
      data-testid="reconciliation-empty"
    />

    <template v-if="status">
      <div class="recon-status">
        <n-tag :type="stateTagType" size="small" data-testid="reconciliation-state">
          {{ stateLabel }}
        </n-tag>
        <span v-if="failureLabel" class="recon-failure" data-testid="reconciliation-failure">
          故障分类：{{ failureLabel }}
        </span>
        <span v-else class="recon-failure text-tertiary" data-testid="reconciliation-failure">
          故障分类：未提供
        </span>
        <span
          v-if="status.source === 'legacy'"
          class="recon-legacy text-tertiary"
          data-testid="reconciliation-legacy"
        >
          兼容读取旧全局对账记录
        </span>
      </div>

      <n-alert
        v-if="failureHint"
        :type="hintType"
        :bordered="false"
        :show-icon="false"
        class="recon-alert"
        data-testid="reconciliation-hint"
      >
        {{ failureHint }}
      </n-alert>

      <n-alert
        v-if="diffCount > 0"
        type="warning"
        :bordered="false"
        :show-icon="false"
        class="recon-alert"
        data-testid="reconciliation-diffs"
      >
        发现 {{ diffCount }} 处持仓/委托/成交差异，请先在柜台端核对；对账恢复前不要依赖本地数据。
      </n-alert>

      <div class="recon-metrics">
        <div class="recon-metric">
          <div class="recon-metric-label">最近成功</div>
          <div class="recon-metric-value num" data-testid="reconciliation-last-success">
            {{ reconcileTimeLabel(status.last_success_at) }}
          </div>
        </div>
        <div class="recon-metric">
          <div class="recon-metric-label">最近同步</div>
          <div class="recon-metric-value num" data-testid="reconciliation-last-sync">
            {{ reconcileTimeLabel(status.last_sync_at) }}
          </div>
        </div>
        <div class="recon-metric">
          <div class="recon-metric-label">重试次数</div>
          <div class="recon-metric-value num" data-testid="reconciliation-retry-count">
            {{ retryCount }}
          </div>
        </div>
        <div class="recon-metric">
          <div class="recon-metric-label">下次重试</div>
          <div class="recon-metric-value num" data-testid="reconciliation-next-retry">
            {{ reconcileTimeLabel(status.next_retry_at) }}
          </div>
        </div>
        <div class="recon-metric">
          <div class="recon-metric-label">外部委托</div>
          <div class="recon-metric-value num" data-testid="reconciliation-external-orders">
            {{ backfill.orders ?? "--" }}
          </div>
        </div>
        <div class="recon-metric">
          <div class="recon-metric-label">外部成交</div>
          <div class="recon-metric-value num" data-testid="reconciliation-external-trades">
            {{ backfill.trades ?? "--" }}
          </div>
        </div>
      </div>

      <div v-if="details.length > 0" class="recon-accounts">
        <div class="recon-accounts-title">账号明细</div>
        <div
          v-for="row in details"
          :key="row.key"
          class="recon-account"
          data-testid="reconciliation-account"
        >
          <div class="recon-account-head">
            <span class="recon-account-name">{{ row.name }}</span>
            <n-tag v-if="row.hasData" :type="row.tagType" size="small">
              {{ row.stateLabel }}
            </n-tag>
            <span v-else class="text-tertiary">暂无对账记录</span>
          </div>
          <div v-if="row.hasData" class="recon-account-meta text-tertiary">
            <span data-testid="reconciliation-account-failure">{{ row.failureLabel }}</span>
            <span class="num">最近成功 {{ row.lastSuccess }}</span>
            <span class="num">重试 {{ row.retryCount }}</span>
            <span class="num">
              外部补账 {{ row.backfill.orders ?? "--" }} 委托 / {{ row.backfill.trades ?? "--" }} 成交
            </span>
          </div>
        </div>
      </div>
    </template>
  </n-card>
</template>

<style scoped>
.reconciliation-card {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.recon-scope {
  margin-left: 8px;
  font-size: 11px;
  font-weight: 400;
  color: var(--text-tertiary);
}
.recon-status {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.recon-failure {
  font-size: 12px;
  color: var(--text-secondary);
}
.recon-legacy {
  font-size: 11px;
}
.recon-alert {
  margin-top: 10px;
  font-size: 12px;
}
.recon-metrics {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
  margin-top: 10px;
}
.recon-metric {
  background: var(--bg-surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 8px 10px;
  min-width: 0;
}
.recon-metric-label {
  font-size: 11px;
  color: var(--text-secondary);
  margin-bottom: 4px;
}
.recon-metric-value {
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.recon-accounts {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}
.recon-accounts-title {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.recon-account {
  margin-bottom: 6px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}
.recon-account:last-child {
  margin-bottom: 0;
}
.recon-account-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.recon-account-name {
  font-size: 13px;
  font-weight: 600;
}
.recon-account-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 4px;
  font-size: 11px;
}
.recon-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 72px;
  font-size: 13px;
}
.recon-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
@media (max-width: 1100px) {
  .recon-metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .recon-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
