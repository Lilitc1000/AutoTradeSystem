<script setup lang="ts">
/** 结算工作台（M4-E-C）：导入结算单并查看持仓/权益对账差异。 */
import { computed, onMounted, reactive, ref } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import { settlementsApi, type SettlementRecord } from "../api/settlements";

const message = useMessage();
const records = ref<SettlementRecord[]>([]);
const loading = ref(false);
const error = ref<string | null>(null);
const selected = ref<SettlementRecord | null>(null);
const importOpen = ref(false);
const importing = ref(false);
const form = reactive({
  format: "ctp" as "ctp" | "csv",
  source: "simnow",
  text: "",
  date: "",
});

const formatOptions = [
  { label: "CTP 标准文本", value: "ctp" },
  { label: "CSV（中英文表头）", value: "csv" },
];

function fmtTime(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtDate(value: string): string {
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

const selectedDiff = computed(() => selected.value?.diff_summary.position_diffs ?? []);

async function refresh() {
  loading.value = true;
  try {
    records.value = (await settlementsApi.list()).settlements;
    if (!selected.value && records.value.length) selected.value = records.value[0];
    if (selected.value) {
      selected.value = records.value.find((row) => row.id === selected.value?.id) ?? records.value[0] ?? null;
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

function openImport() {
  form.format = "ctp";
  form.source = "simnow";
  form.text = "";
  form.date = "";
  error.value = null;
  importOpen.value = true;
}

async function submitImport() {
  if (!form.text.trim()) {
    message.warning("请粘贴结算单内容");
    return;
  }
  importing.value = true;
  error.value = null;
  try {
    if (form.format === "ctp") {
      const result = await settlementsApi.importCtp(form.text, form.source);
      message.success(`已导入 ${result.date}，${result.ok ? "对账通过" : "存在差异"}`);
    } else {
      const result = await settlementsApi.importCsv(form.text, form.source, form.date || undefined);
      message.success(`已导入 ${result.imported} 组结算数据`);
    }
    importOpen.value = false;
    await refresh();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    importing.value = false;
  }
}

onMounted(refresh);
</script>

<template>
  <div class="settlements">
    <div class="page-head">
      <div>
        <div class="page-title">结算</div>
        <div class="page-sub">CTP / 券商结算单导入 · 持仓与权益对账 · 日终快照</div>
      </div>
      <n-space>
        <n-button size="small" @click="refresh">刷新</n-button>
        <n-button size="small" type="primary" @click="openImport">导入结算单</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">{{ error }}</n-alert>

    <div class="layout">
      <n-card class="list-card" title="结算记录">
        <n-spin :show="loading">
          <div v-if="records.length === 0 && !loading" class="empty-block">
            <n-empty description="还没有结算记录" />
          </div>
          <div
            v-for="row in records"
            :key="row.id"
            class="record"
            :class="{ active: row.id === selected?.id }"
            @click="selected = row"
          >
            <div class="record-head">
              <span class="num">{{ fmtDate(row.date) }}</span>
              <n-tag size="tiny" :bordered="false" :type="row.diff_summary.ok ? 'success' : 'error'">
                {{ row.diff_summary.ok ? "通过" : "差异" }}
              </n-tag>
            </div>
            <div class="record-meta">{{ row.source }} · 持仓 {{ row.diff_summary.settlement_position_count ?? 0 }}</div>
            <div class="record-meta">导入 {{ fmtTime(row.imported_at) }}</div>
          </div>
        </n-spin>
      </n-card>

      <n-card class="detail-card">
        <n-empty v-if="!selected" description="选择一条结算记录查看详情" />
        <template v-else>
          <div class="detail-head">
            <div>
              <div class="detail-title">{{ fmtDate(selected.date) }} · {{ selected.source }}</div>
              <div class="detail-meta">导入时间 {{ fmtTime(selected.imported_at) }}</div>
            </div>
            <n-tag :bordered="false" :type="selected.diff_summary.ok ? 'success' : 'error'">
              {{ selected.diff_summary.ok ? "对账通过" : "存在差异" }}
            </n-tag>
          </div>

          <div class="metrics">
            <div class="metric"><div class="metric-label">结算权益</div><div class="metric-value num">{{ selected.diff_summary.equity ?? "-" }}</div></div>
            <div class="metric"><div class="metric-label">本地持仓</div><div class="metric-value num">{{ selected.diff_summary.local_position_count ?? "-" }}</div></div>
            <div class="metric"><div class="metric-label">结算持仓</div><div class="metric-value num">{{ selected.diff_summary.settlement_position_count ?? "-" }}</div></div>
            <div class="metric"><div class="metric-label">差异</div><div class="metric-value num" :class="selected.diff_summary.ok ? 'text-up' : 'text-down'">{{ selectedDiff.length }}</div></div>
          </div>

          <div class="section-label">资金</div>
          <div class="cash-list">
            <span v-for="(value, key) in selected.diff_summary.cash ?? {}" :key="key" class="cash-item num">
              {{ key }}: {{ value }}
            </span>
            <span v-if="!Object.keys(selected.diff_summary.cash ?? {}).length" class="muted">无资金字段</span>
          </div>

          <div class="section-label">持仓差异</div>
          <div v-if="selectedDiff.length" class="diff-list">
            <div v-for="(diff, index) in selectedDiff" :key="index" class="diff-item">{{ diff }}</div>
          </div>
          <n-empty v-else description="本地持仓与结算持仓一致" />
        </template>
      </n-card>
    </div>

    <n-modal v-model:show="importOpen" preset="card" title="导入结算单" class="modal-card">
      <n-form label-placement="top" size="small">
        <n-form-item label="格式">
          <n-select v-model:value="form.format" :options="formatOptions" />
        </n-form-item>
        <n-form-item label="来源">
          <n-input v-model:value="form.source" placeholder="simnow / broker" />
        </n-form-item>
        <n-form-item v-if="form.format === 'csv'" label="日期（CSV 未包含时使用）">
          <n-input v-model:value="form.date" placeholder="2026-11-03" />
        </n-form-item>
        <n-form-item label="结算单内容">
          <n-input
            v-model:value="form.text"
            type="textarea"
            :autosize="{ minRows: 8, maxRows: 20 }"
            placeholder="粘贴 CTP 结算单文本或 CSV 内容"
          />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="importOpen = false">取消</n-button>
          <n-button size="small" type="primary" :loading="importing" @click="submitImport">导入</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.settlements { padding: 4px 0 24px; }
.page-head { display: flex; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
.page-title { font-size: 18px; font-weight: 600; }
.page-sub { margin-top: 4px; font-size: 12px; color: var(--text-tertiary); }
.page-alert { margin-bottom: 10px; }
.layout { display: grid; grid-template-columns: 300px minmax(0, 1fr); gap: 12px; }
.list-card, .detail-card { min-height: 540px; }
.record { padding: 9px 10px; border-radius: 8px; cursor: pointer; border: 1px solid transparent; margin-bottom: 4px; }
.record:hover { background: var(--bg-hover); }
.record.active { background: var(--accent-soft); border-color: var(--accent); }
.record-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px; font-weight: 600; }
.record-meta { margin-top: 3px; font-size: 11px; color: var(--text-tertiary); }
.detail-head { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 12px; }
.detail-title { font-size: 15px; font-weight: 600; }
.detail-meta { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin: 8px 0 16px; }
.metric { padding: 9px 10px; border: 1px solid var(--border); border-radius: 8px; }
.metric-label { font-size: 11px; color: var(--text-tertiary); }
.metric-value { margin-top: 4px; font-size: 16px; font-weight: 600; }
.section-label { margin: 14px 0 8px; font-size: 12px; color: var(--text-secondary); }
.cash-list { display: flex; flex-wrap: wrap; gap: 8px; }
.cash-item { padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; font-size: 12px; }
.diff-list { border-top: 1px solid var(--border); }
.diff-item { padding: 8px 4px; border-bottom: 1px solid var(--border); color: var(--danger); font-size: 12px; }
.muted { color: var(--text-tertiary); font-size: 12px; }
.empty-block { padding: 36px 0; }
.modal-card { width: 720px; max-width: 94vw; }
.num { font-variant-numeric: tabular-nums; }
@media (max-width: 900px) {
  .layout { grid-template-columns: 1fr; }
  .metrics { grid-template-columns: repeat(2, 1fr); }
}
</style>
