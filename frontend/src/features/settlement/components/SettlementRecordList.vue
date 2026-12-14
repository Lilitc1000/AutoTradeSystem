<script setup lang="ts">
/** 结算记录列表：筛选、分页与记录行。
 *
 *  分页/筛选状态由页面持有；这里只渲染并转发用户动作，避免“新筛选 + 旧数据”错乱。
 *  总视图显示后端 account_name；单账号/owner 视图保持 source 映射。
 */
import {
  NButton,
  NCard,
  NDatePicker,
  NEmpty,
  NPagination,
  NSelect,
  NSpin,
  NTag,
} from "naive-ui";
import type { SelectOption } from "naive-ui";
import type { SettlementRecord } from "../../../api/settlements";
import { fmtDate, fmtTime, sourceLabel } from "../lib/settlementDisplay";

defineProps<{
  records: SettlementRecord[];
  selectedId: number | null;
  loading: boolean;
  noAccountEmpty: boolean;
  viewingOther: boolean;
  aggregateView: boolean;
  showAccountName: boolean;
  listScope: "active" | "all" | number;
  accountOptions: SelectOption[];
  recordRange: [number, number] | null;
  page: number;
  pageSize: number;
  total: number;
  pageSizeOptions: { label: string; value: number }[];
  accounts: { id: number; name: string }[];
}>();

const emit = defineEmits<{
  select: [row: SettlementRecord];
  "update:listScope": [value: string | number | null];
  "scope-change": [value: string | number | null];
  "record-range-change": [value: number | [number, number] | null];
  "page-change": [page: number];
  "page-size-change": [size: number];
}>();

function onScopeChange(value: string | number | null): void {
  emit("update:listScope", value);
  emit("scope-change", value);
}

function onRangeChange(value: number | [number, number] | null): void {
  emit("record-range-change", value);
}

function onPageChange(value: number): void {
  emit("page-change", value);
}

function onPageSizeChange(value: string | number): void {
  emit("page-size-change", Number(value));
}
</script>

<template>
  <n-card class="list-card" title="结算记录">
    <div class="record-filters">
      <n-select
        v-if="!viewingOther"
        :value="listScope"
        :options="accountOptions"
        size="small"
        data-testid="settlements-scope"
        @update:value="onScopeChange"
      />
      <n-date-picker
        :value="recordRange"
        type="daterange"
        size="small"
        clearable
        start-placeholder="开始日期"
        end-placeholder="结束日期"
        data-testid="settlements-record-range"
        @update:value="onRangeChange"
      />
    </div>
    <n-spin :show="loading">
      <div v-if="noAccountEmpty" class="empty-block" data-testid="no-active-account">
        <n-empty :description="viewingOther ? '该用户暂无交易账号' : '未激活交易账号，无法查看结算记录'">
          <template #extra>
            <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">前往交易账号页</n-button>
          </template>
        </n-empty>
      </div>
      <div v-else-if="records.length === 0 && !loading" class="empty-block">
        <n-empty
          :description="
            viewingOther
              ? '该用户还没有结算记录'
              : aggregateView
                ? '全部账号还没有结算记录'
                : '当前账号还没有结算记录'
          "
        />
      </div>
      <div
        v-for="row in records"
        :key="row.id"
        class="record"
        :class="{ active: row.id === selectedId }"
        data-testid="settlement-row"
        @click="emit('select', row)"
      >
        <div class="record-head">
          <span class="num">{{ fmtDate(row.date) }}</span>
          <n-tag size="tiny" :bordered="false" :type="row.diff_summary.ok ? 'success' : 'error'">
            {{ row.diff_summary.ok ? "通过" : "差异" }}
          </n-tag>
        </div>
        <div class="record-meta">
          <!-- 总视图显示后端 account_name；单账号/owner 视图保持 source 映射现状。 -->
          <span v-if="showAccountName" data-testid="settlement-account">{{ row.account_name }}</span>
          <span v-else>{{ sourceLabel(row.source, accounts) }}</span>
          · 持仓 {{ row.diff_summary.settlement_position_count ?? 0 }}
        </div>
        <div class="record-meta">导入 {{ fmtTime(row.imported_at) }}</div>
      </div>
      <div v-if="total > 0" class="record-footer">
        <span class="pager-total num" data-testid="settlements-total">共 {{ total }} 条</span>
        <n-pagination
          size="small"
          :page="page"
          :page-size="pageSize"
          :item-count="total"
          :page-slot="3"
          data-testid="settlements-pagination"
          @update:page="onPageChange"
        />
        <n-select
          :value="pageSize"
          :options="pageSizeOptions"
          size="tiny"
          style="width: 104px"
          data-testid="settlements-page-size"
          @update:value="onPageSizeChange"
        />
      </div>
    </n-spin>
  </n-card>
</template>

<style scoped>
.list-card {
  min-height: 540px;
}
.record {
  padding: 9px 10px;
  border-radius: 8px;
  cursor: pointer;
  border: 1px solid transparent;
  margin-bottom: 4px;
}
.record:hover {
  background: var(--bg-hover);
}
.record.active {
  background: var(--accent-soft);
  border-color: var(--accent);
}
.record-filters {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 10px;
}
.record-filters :deep(.n-date-picker) {
  width: 100%;
}
.record-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}
.pager-total {
  margin-right: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.record-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  font-weight: 600;
}
.record-meta {
  margin-top: 3px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.empty-block {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 360px;
  padding: 24px 0;
}
.num {
  font-variant-numeric: tabular-nums;
}
</style>
