<script setup lang="ts">
/** 结算单导入弹窗：浏览器读取文本后由页面调用 `import-auto`（不做 multipart）。
 *
 *  - 文件内容只在浏览器读取文本，不做 multipart（C20）；
 *  - 格式由后端自动识别；日期仅在 CSV 未包含日期时使用；
 *  - API 错误/结果由页面持有并传入，弹窗内渲染（页面级 n-alert 会被遮罩挡住）。
 */
import { computed, reactive, ref, watch } from "vue";
import { NAlert, NButton, NForm, NFormItem, NInput, NModal, NSelect, NSpace, NTag } from "naive-ui";
import type { SettlementAutoResult } from "../../../api/settlements";
import { formatFileSize, readFileText } from "../../../lib/fileText";
import { errorText } from "../../../lib/errors";
import { fmtDate, formatLabel, sourceLabel } from "../lib/settlementDisplay";
import type { SettlementImportPayload } from "../lib/settlementImport";

const props = defineProps<{
  show: boolean;
  /** 每次打开自增：重置本地文件/表单状态。 */
  openKey: number;
  accountId: number | null;
  accountName: string;
  importing: boolean;
  /** 页面侧 API 错误。 */
  importError: string | null;
  importResult: SettlementAutoResult | null;
  accounts: { id: number; name: string }[];
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [payload: SettlementImportPayload];
  "reset-result": [];
}>();

const form = reactive({ source: "simnow", date: "" });
const localError = ref<string | null>(null);
const importFileName = ref("");
const importFileSize = ref(0);
const importText = ref("");
const dragActive = ref(false);
const fileInput = ref<HTMLInputElement | null>(null);

const sourceOptions = [
  { label: "SimNow", value: "simnow" },
  { label: "券商", value: "broker" },
];

const displayError = computed(() => props.importError ?? localError.value);
const showModal = computed({
  get: () => props.show,
  set: (value: boolean) => emit("update:show", value),
});

function resetLocal(): void {
  form.source = "simnow";
  form.date = "";
  localError.value = null;
  importFileName.value = "";
  importFileSize.value = 0;
  importText.value = "";
  dragActive.value = false;
}

watch(
  () => props.openKey,
  () => resetLocal(),
  { immediate: true },
);

function pickFile() {
  fileInput.value?.click();
}

async function setFile(file: File) {
  localError.value = null;
  emit("reset-result");
  try {
    const text = await readFileText(file);
    importText.value = text;
    importFileName.value = file.name;
    importFileSize.value = file.size;
    if (!text.trim()) localError.value = "文件内容为空，请选择结算单文件";
  } catch (e) {
    localError.value = errorText(e, "读取文件失败，请重试");
  }
}

async function onFilePicked(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = "";
  if (file) await setFile(file);
}

async function onDrop(event: DragEvent) {
  dragActive.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (file) await setFile(file);
}

function clearFile() {
  if (props.importing) return;
  importFileName.value = "";
  importFileSize.value = 0;
  importText.value = "";
  localError.value = null;
  emit("reset-result");
}

function submitImport() {
  if (props.importing) return;
  const accountId = props.accountId;
  if (accountId === null) {
    localError.value = "未激活交易账号，无法导入结算单";
    return;
  }
  if (!importText.value.trim()) {
    localError.value = "请选择结算单文件";
    return;
  }
  if (form.date && !/^\d{4}-\d{2}-\d{2}$/.test(form.date.trim())) {
    localError.value = "日期格式应为 YYYY-MM-DD";
    return;
  }
  emit("submit", {
    text: importText.value,
    account_id: accountId,
    source: form.source,
    date: form.date.trim() || null,
  });
}

function requestClose() {
  if (props.importing) return;
  showModal.value = false;
}
</script>

<template>
  <n-modal
    :show="showModal"
    preset="card"
    title="导入结算单"
    style="width: 620px; max-width: 94vw"
    :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
    data-testid="settlements-import-modal"
    :mask-closable="!importing"
    :close-on-esc="!importing"
    :closable="!importing"
    @update:show="(value: boolean) => (value ? (showModal = true) : requestClose())"
  >
    <n-alert v-if="displayError" type="error" :bordered="false" class="page-alert" data-testid="settlements-import-error">
      {{ displayError }}
    </n-alert>

    <n-form label-placement="top" size="small">
      <n-form-item label="交易账号">
        <span class="account-fixed" data-testid="settlements-import-account">
          {{ accountName || "未激活交易账号" }}
        </span>
      </n-form-item>

      <n-form-item label="结算单文件" required>
        <div class="file-field">
          <input
            ref="fileInput"
            type="file"
            accept=".txt,.csv,text/plain,text/csv"
            class="hidden-input"
            data-testid="settlements-import-file-input"
            @change="onFilePicked"
          />
          <div
            class="drop-zone"
            :class="{ active: dragActive }"
            data-testid="settlements-drop-zone"
            @click="pickFile"
            @dragover.prevent="dragActive = true"
            @dragleave.prevent="dragActive = false"
            @drop.prevent="onDrop"
          >
            <template v-if="importFileName">
              <div class="file-name">{{ importFileName }}</div>
              <div class="file-meta">
                {{ formatFileSize(importFileSize) }} · 已读取 {{ importText.length }} 字符
                <n-button size="tiny" tertiary :disabled="importing" @click.stop="clearFile">移除</n-button>
              </div>
            </template>
            <template v-else>
              <div class="drop-title">选择文件或拖拽到此处</div>
              <div class="drop-hint">支持 CTP 标准文本 / 标准 CSV；格式由后端自动识别</div>
            </template>
          </div>
        </div>
      </n-form-item>

      <n-form-item label="来源">
        <n-select v-model:value="form.source" :options="sourceOptions" />
      </n-form-item>
      <n-form-item label="日期（CSV 未包含日期时使用）">
        <n-input v-model:value="form.date" placeholder="YYYY-MM-DD（可留空）" />
      </n-form-item>
    </n-form>

    <div v-if="importResult" class="import-result" data-testid="settlements-import-result">
      <div class="import-result-head">
        <span
          >识别格式：<strong>{{ formatLabel(importResult.format) }}</strong></span
        >
        <n-tag size="small" :bordered="false" type="success">导入 {{ importResult.imported }} 组</n-tag>
      </div>
      <div v-for="(item, index) in importResult.results" :key="index" class="import-row">
        <span class="num">{{ fmtDate(item.date) }}</span>
        <span>{{ sourceLabel(item.source, accounts) }}</span>
        <n-tag size="tiny" :bordered="false" :type="item.ok ? 'success' : 'error'">
          {{ item.ok ? "对账通过" : `差异 ${item.position_diffs.length}` }}
        </n-tag>
        <span class="num">权益 {{ item.equity ?? "--" }}</span>
      </div>
    </div>

    <template #footer>
      <n-space justify="end">
        <n-button size="small" :disabled="importing" @click="requestClose">
          {{ importResult ? "完成" : "取消" }}
        </n-button>
        <n-button
          v-if="!importResult"
          size="small"
          type="primary"
          :loading="importing"
          :disabled="!importText.trim()"
          data-testid="settlements-import-submit"
          @click="submitImport"
        >
          导入
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.page-alert {
  margin-bottom: 10px;
}
.account-fixed {
  font-size: 13px;
  color: var(--text-primary);
}
.hidden-input {
  display: none;
}
.file-field {
  width: 100%;
}
.drop-zone {
  border: 1px dashed var(--border-strong);
  border-radius: 8px;
  padding: 18px 16px;
  text-align: center;
  cursor: pointer;
  transition:
    border-color var(--transition),
    background var(--transition);
}
.drop-zone:hover,
.drop-zone.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.drop-title {
  font-size: 13px;
  color: var(--text-primary);
}
.drop-hint {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.file-name {
  font-size: 13px;
  color: var(--text-primary);
  word-break: break-all;
}
.file-meta {
  margin-top: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.import-result {
  margin-top: 8px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.import-result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-size: 12px;
  margin-bottom: 8px;
}
.import-row {
  display: grid;
  grid-template-columns: 100px 1fr auto 140px;
  gap: 8px;
  align-items: center;
  padding: 5px 0;
  border-top: 1px solid var(--border);
  font-size: 12px;
}
.num {
  font-variant-numeric: tabular-nums;
}
</style>
