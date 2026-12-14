<script setup lang="ts">
/** 结算记录详情：对账摘要、结构化板块与 CSV 导出。
 *
 *  - 只展示 parsed 且有内容的板块；旧行/JSON/快照按 sections_status 显式降级；
 *  - 详情永不展示原文，也不提供原文入口（INV-S2-16）；
 *  - 导出仅 CSV（页面负责 fetch→blob），无可导出内容时禁用。
 */
import { computed } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NCollapse,
  NCollapseItem,
  NEmpty,
  NSpace,
  NSpin,
  NTag,
} from "naive-ui";
import type { SettlementDetail, SettlementRecord } from "../../../api/settlements";
import {
  cashLabel,
  cellText,
  cellValue,
  fmtDate,
  fmtTime,
  fundsAvailable,
  fundsItems,
  sectionRows,
  sourceLabel,
  tableColumns,
  unparsedSections,
  visibleSections,
} from "../lib/settlementDisplay";

const props = defineProps<{
  selected: SettlementRecord | null;
  detail: SettlementDetail | null;
  detailLoading: boolean;
  detailError: string | null;
  detailLegacy: boolean;
  exporting: boolean;
  exportError: string | null;
  exportable: boolean;
  exportVisible: boolean;
  noAccountEmpty: boolean;
  accounts: { id: number; name: string }[];
  showAccountName: boolean;
}>();

const emit = defineEmits<{
  export: [];
  "retry-detail": [];
}>();

const selectedDiff = computed(() => props.selected?.diff_summary.position_diffs ?? []);
const sections = computed(() => visibleSections(props.detail));
const unparsed = computed(() => unparsedSections(props.detail));
const sectionsDerived = computed(() => sections.value.some((section) => section.derived));
const reconcileCashVisible = computed(
  () => !props.detailLoading && !fundsAvailable(props.detail),
);
</script>

<template>
  <n-card class="detail-card">
    <n-empty
      v-if="!selected"
      :description="noAccountEmpty ? '未激活交易账号' : '选择一条结算记录查看详情'"
    />
    <template v-else>
      <div class="detail-head">
        <div>
          <div class="detail-title">{{ fmtDate(selected.date) }} · {{ sourceLabel(selected.source, accounts) }}</div>
          <div class="detail-meta">
            <template v-if="showAccountName">账号 {{ selected.account_name }} · </template>
            导入时间 {{ fmtTime(selected.imported_at) }}
          </div>
        </div>
        <n-space :size="8" align="center">
          <n-button
            v-if="exportVisible"
            size="small"
            data-testid="settlement-export"
            :loading="exporting"
            :disabled="!exportable"
            :title="exportable ? '下载 CSV（UTF-8 BOM · 17 列中文表头）' : '该结算单没有可导出的板块或持仓'"
            @click="emit('export')"
          >
            导出 CSV
          </n-button>
          <n-tag :bordered="false" :type="selected.diff_summary.ok ? 'success' : 'error'">
            {{ selected.diff_summary.ok ? "对账通过" : "存在差异" }}
          </n-tag>
        </n-space>
      </div>

      <div
        v-if="exportVisible && !exportable"
        class="muted export-hint"
        data-testid="settlement-export-hint"
      >
        无可导出内容
      </div>

      <n-alert
        v-if="exportError"
        type="error"
        :bordered="false"
        class="page-alert"
        data-testid="settlement-export-error"
      >
        {{ exportError }}
      </n-alert>

      <n-collapse class="detail-collapse">
        <n-collapse-item title="结算详情（对账差异）" name="detail">
          <div class="metrics sub-metrics">
            <div class="metric"><div class="metric-label">结算权益</div><div class="metric-value small num">{{ selected.diff_summary.equity ?? "--" }}</div></div>
            <div class="metric"><div class="metric-label">本地持仓</div><div class="metric-value small num">{{ selected.diff_summary.local_position_count ?? "--" }}</div></div>
            <div class="metric"><div class="metric-label">结算持仓</div><div class="metric-value small num">{{ selected.diff_summary.settlement_position_count ?? "--" }}</div></div>
            <div class="metric">
              <div class="metric-label">差异</div>
              <div class="metric-value small">
                <n-tag size="small" :bordered="false" :type="selectedDiff.length ? 'warning' : 'success'" class="num">
                  {{ selectedDiff.length }}
                </n-tag>
              </div>
            </div>
          </div>

          <div v-if="reconcileCashVisible" data-testid="settlement-reconcile-cash">
            <div class="section-label">对账资金摘要</div>
            <div class="cash-list">
              <span v-for="(value, key) in selected.diff_summary.cash ?? {}" :key="key" class="cash-item num">
                {{ cashLabel(key) }}：{{ value }}
              </span>
              <span v-if="!Object.keys(selected.diff_summary.cash ?? {}).length" class="muted">无对账资金字段</span>
            </div>
          </div>

          <div class="section-label">持仓差异</div>
          <div v-if="selectedDiff.length" class="diff-list">
            <div v-for="(diff, index) in selectedDiff" :key="index" class="diff-item">{{ diff }}</div>
          </div>
          <n-empty v-else description="本地持仓与结算持仓一致" />
        </n-collapse-item>
      </n-collapse>

      <!-- 结构化板块。只展示 parsed 且有内容的板块；旧行/快照显式降级。 -->
      <div class="sections" data-testid="settlement-sections">
        <n-spin :show="detailLoading">
          <div
            v-if="detailLoading"
            class="muted section-loading"
            data-testid="settlement-sections-loading"
          >
            加载完整板块…
          </div>
          <n-alert
            v-if="detailError"
            type="error"
            :bordered="false"
            class="page-alert"
            data-testid="settlement-detail-error"
          >
            <div class="alert-row">
              <span>完整板块加载失败：{{ detailError }}</span>
              <n-button size="tiny" tertiary data-testid="settlement-detail-retry" @click="emit('retry-detail')">
                重试
              </n-button>
            </div>
          </n-alert>
          <n-alert
            v-else-if="detailLegacy"
            type="info"
            :bordered="false"
            class="page-alert"
            data-testid="settlement-detail-legacy"
          >
            历史记录仅保留对账摘要，无完整板块。
          </n-alert>
          <template v-else-if="detail">
            <n-alert
              v-if="detail.sections_status === 'legacy_missing'"
              type="info"
              :bordered="false"
              class="page-alert"
              data-testid="settlement-sections-legacy"
            >
              历史记录仅保留对账摘要，无完整板块。
            </n-alert>
            <n-alert
              v-if="detail.sections_status === 'raw_missing'"
              type="warning"
              :bordered="false"
              class="page-alert"
              data-testid="settlement-sections-raw-missing"
            >
              原始结算单未留存（结构化导入），无法展示完整板块；以下为导入时整理后的结构化数据。
            </n-alert>
            <n-alert
              v-if="detail.sections_status === 'snapshot_only'"
              type="warning"
              :bordered="false"
              class="page-alert"
              data-testid="settlement-sections-snapshot"
            >
              该记录来自自动快照，未保留原文；以下为导入时整理后的结构化数据。
            </n-alert>
            <n-alert
              v-if="detail.sections_status === 'partial'"
              type="warning"
              :bordered="false"
              class="page-alert"
              data-testid="settlement-sections-partial"
            >
              部分板块未能解析，已解析板块照常展示；未解析原因见下。
            </n-alert>
            <n-alert
              v-for="warning in unparsed"
              :key="warning.key"
              type="warning"
              :bordered="false"
              class="page-alert"
              :data-testid="`settlement-unparsed-${warning.key}`"
            >
              {{ warning.label }}未能解析：{{ warning.reason }}
            </n-alert>
            <div
              v-if="sectionsDerived"
              class="muted derived-note"
              data-testid="settlement-derived-note"
            >
              持仓明细（来自导入留档）：仅用于展示与导出，不代表本次对账口径。
            </div>

            <div
              v-if="sections.length"
              class="sections-head"
            >
              <span class="section-label">结算单板块</span>
            </div>

            <n-collapse
              v-if="sections.length"
              :key="detail.id"
              class="section-collapse"
              display-directive="show"
              :default-expanded-names="sections.length ? [sections[0].key] : []"
            >
              <n-collapse-item
                v-for="section in sections"
                :key="section.key"
                :name="section.key"
                :title="section.label"
                :data-testid="`settlement-section-${section.key}`"
              >
                <div class="section-table-wrap">
                  <table v-if="section.key === 'funds'" class="section-table">
                    <thead>
                      <tr>
                        <th>项目</th>
                        <th class="numeric">金额</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr
                        v-for="(item, index) in fundsItems(detail)"
                        :key="`${item.key ?? item.label ?? 'item'}-${index}`"
                      >
                        <td>{{ cellText(item.label) }}</td>
                        <td class="numeric num">{{ cellText(item.value) }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <table v-else class="section-table">
                    <thead>
                      <tr>
                        <th
                          v-for="column in tableColumns(section.key)"
                          :key="column.key"
                          :class="{ numeric: column.numeric }"
                        >
                          {{ column.label }}
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(row, index) in sectionRows(detail, section.key)" :key="index">
                        <td
                          v-for="column in tableColumns(section.key)"
                          :key="column.key"
                          :class="{ numeric: column.numeric, num: column.numeric }"
                        >
                          {{ cellValue(row, column.key) }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </n-collapse-item>
            </n-collapse>
            <n-empty
              v-else
              class="section-empty"
              description="暂无可展示的结构化板块"
              data-testid="settlement-sections-empty"
            />
          </template>
        </n-spin>
      </div>
    </template>
  </n-card>
</template>

<style scoped>
.detail-card {
  min-height: 540px;
}
.detail-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 12px;
}
.detail-title {
  font-size: 16px;
  font-weight: 600;
}
.detail-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.page-alert {
  margin-bottom: 10px;
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  margin: 8px 0 14px;
}
.metric {
  padding: 9px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  min-width: 0;
  cursor: default;
}
.metric-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.metric-value {
  margin-top: 4px;
  font-size: 20px;
  font-weight: 600;
  white-space: nowrap;
}
.metric-value.small {
  font-size: 16px;
}
.sub-metrics {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.section-label {
  display: block;
  margin: 12px 0 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.detail-collapse {
  margin-top: 18px;
}
.sections {
  margin-top: 0;
}
/* 两个独立 n-collapse 拼接：上方补一个分组标题，不跨容器补 border/padding。 */
.sections-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 16px 0 4px;
}
.sections-head .section-label {
  margin: 0;
  font-weight: 600;
}
.section-collapse {
  margin-top: 0;
}
.section-empty {
  padding: 20px 0;
}
.section-loading {
  padding: 16px 0;
}
.derived-note {
  margin: -2px 0 8px;
}
.export-hint {
  font-size: 11px;
}
.section-table-wrap {
  max-height: 320px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.section-table {
  width: 100%;
  min-width: 480px;
  border-collapse: collapse;
  font-size: 12px;
}
.section-table th,
.section-table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
  text-align: left;
}
.section-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: var(--bg-surface-2);
  color: var(--text-tertiary);
  font-weight: 500;
}
.section-table td.numeric,
.section-table th.numeric {
  text-align: right;
}
.section-table tbody tr:last-child td {
  border-bottom: none;
}
.section-table tbody tr:hover {
  background: var(--bg-hover);
}
.cash-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.cash-item {
  padding: 5px 8px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 12px;
}
.diff-list {
  border-top: 1px solid var(--border);
}
.diff-item {
  padding: 8px 4px;
  border-bottom: 1px solid var(--border);
  color: var(--danger, #f0304a);
  font-size: 12px;
}
.muted {
  color: var(--text-tertiary);
  font-size: 12px;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 1100px) {
  .metrics {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@media (max-width: 760px) {
  .metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
