<script setup lang="ts">
/** 参数扫描弹窗（UI 复审 P1 两视图改造）。
 *
 *  交互约束：
 *  - **配置 / 结果两视图**：结果不再嵌在配置表单尾部；提交后切到结果视图，
 *    结果有独立标题与固定头部，可“返回配置”修改后重新扫描；
 *  - 成功、部分失败、预检错误都进入结果视图；预检错误可返回配置修改；
 *  - 信号周期多选（1..4，checkbox）+ 单执行周期；**慢执行合法**，只提示不阻断；
 *  - 慢执行提示：等待下一根执行 bar、open 前用已收盘信号数据重确认、失效丢弃、不承诺立即成交；
 *  - 候选组合实时展示（CODE = 信号周期 × 参数网格；IR = 仅参数网格）；空选择/候选超限在请求前中文阻断；
 *  - 扫描参数来自策略最新版本 schema：只接受 int 字段，float/bool/string/enum 不进入；
 *    没有可扫描字段时明确提示并禁止提交；
 *  - IR 最新版本可扫描：不渲染复权控件（IR 不适用复权，payload 固定 roll_adjust=none），
 *    其余字段仍由 schema 动态生成；
 *  - 扫描请求同步等待结果，但后端只投递队列、由 `backtest_worker` 在沙箱执行；
 *    提交中禁用重复提交，关闭/取消只停止前端等待（后端继续）；
 *  - 结果行同时标注信号周期与执行周期，单候选失败独立列表，不按 0 冒充成功；
 *  - 结果展示 pending_stats（中文标签，标题不再中英混排）；快执行无慢执行组合时整组
 *    显示“不适用”，缺失字段显示“不适用”并置灰，不得用 0 冒充。
 *
 *  品种树/流动性提示沿用页面传入的 instruments，避免组件重复拉取接口。
 */

import { computed, h, nextTick, reactive, ref, watch } from "vue";
import {
  NAlert,
  NButton,
  NCheckbox,
  NCheckboxGroup,
  NDatePicker,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
  NTooltip,
  NTreeSelect,
  useMessage,
} from "naive-ui";
import type { SelectOption, TreeSelectOption } from "naive-ui";
import type { InstrumentItem, LiquidityMeta } from "../../api/market";
import { ApiAbortError } from "../../api/client";
import {
  buildInstrumentTree,
  buildLiquidityNotice,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
  type InstrumentTreeNode,
} from "../../lib/instrumentGroups";
import { validateDateRange } from "../../lib/backtest_display";
import { changeClass, fmt } from "../../lib/format";
import type { RollAdjustMode } from "../../api/backtest";
import type { StrategyKind } from "../../api/strategies";
import { ScanError, scanApi, type ScanResponse } from "./api";
import {
  DEFAULT_ROLL_ADJUST,
  MAX_SCAN_CANDIDATES,
  PENDING_STATS_TITLE,
  PENDING_STATS_TOOLTIP,
  ROLL_ADJUST_OPTIONS,
  SCAN_INTERVAL_OPTIONS,
  buildCandidatePreview,
  buildScanGrid,
  buildScanParamFields,
  buildScanPayload,
  isSlowExecution,
  normalizeSignalIntervals,
  pendingStatRows,
  rollAdjustLabel,
  scanDefaultGridValues,
  scanParamDefaults,
  slowExecutionNotice,
  validateScanGridValues,
  validateScanIntervals,
  type ScanGridRow,
  type ScanParamField,
} from "./scan";

const props = defineProps<{
  show: boolean;
  /** 当前回测任务的策略 id；扫描请求必须显式携带。 */
  strategyId: string;
  /** 策略最新版本（current_version）；扫描请求必须显式携带。 */
  strategyVersion: number;
  /** 策略最新版本类型；IR 不适用复权，隐藏复权控件并固定 roll_adjust=none。 */
  strategyKind: StrategyKind | null;
  /** 策略最新版本参数与 schema；用于动态生成基础参数与网格字段。 */
  scanParams: Record<string, unknown> | null;
  scanParamsSchema: Record<string, unknown> | null;
  defaultSymbols: string[];
  defaultSignalInterval: string;
  /** IR：PLAN 的完整评估周期列表（只读全选）；CODE 可省略，回退单值。 */
  defaultSignalIntervals?: string[];
  /** 报告里的真实执行周期；缺失时回退到信号周期。 */
  defaultExecutionInterval: string;
  defaultCapital: string;
  defaultRiskPct: string;
  defaultStopMultiplier: string;
  instruments: InstrumentItem[];
  liquidityMeta: LiquidityMeta | null;
  instrumentsLoading: boolean;
  instrumentsError: string | null;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  "retry-instruments": [];
}>();

const message = useMessage();
const scanOpen = computed({
  get: () => props.show,
  set: (value: boolean) => emit("update:show", value),
});

/** 只把 schema 中 type=int 的字段纳入扫描；float/bool/string/enum 不进入。 */
const scanFields = computed<ScanParamField[]>(() =>
  buildScanParamFields(props.scanParamsSchema, props.scanParams),
);

/** IR 不适用复权：隐藏复权控件，提交时固定 none（后端同样忽略请求值）。 */
const isIr = computed(() => props.strategyKind === "IR");

const noScanFields = computed(() => scanFields.value.length === 0);

function defaultGridRows(): ScanGridRow[] {
  const first = scanFields.value[0];
  if (!first) return [];
  // IR 按字段 min/max 生成默认值，避免 max<20 时固定 5,10,20 打开即超限；CODE 保持原默认。
  const values = isIr.value ? scanDefaultGridValues(first).join(", ") : "5, 10, 20";
  return [{ key: first.key, values }];
}

interface ScanFormState {
  symbolKeys: string[];
  signalIntervals: string[];
  executionInterval: string;
  paramValues: Record<string, number | null>;
  gridRows: ScanGridRow[];
  capital: string;
  riskPct: string;
  stopMultiplier: string;
  startDate: string | null;
  endDate: string | null;
  rollAdjust: RollAdjustMode;
}

const form = reactive<ScanFormState>({
  symbolKeys: [],
  signalIntervals: [],
  executionInterval: "",
  paramValues: scanParamDefaults(scanFields.value, null),
  gridRows: defaultGridRows(),
  capital: "1000000",
  riskPct: "0.01",
  stopMultiplier: "2",
  startDate: null,
  endDate: null,
  rollAdjust: DEFAULT_ROLL_ADJUST,
});

/** 两视图：配置 → 结果。结果不再位于配置尾部，避免层级低于配置。 */
const view = ref<"config" | "results">("config");
/** 两视图各自独立滚动；切换/重开时必须复位，避免上次残留的 scrollTop 把候选组合顶出视口。 */
const configScrollEl = ref<HTMLElement | null>(null);
const resultScrollEl = ref<HTMLElement | null>(null);
const loading = ref(false);
const cancelled = ref(false);
const error = ref<string | null>(null);
/** 后端错误码：仅用于在错误提示下补“下一步”，不作为用户可见文案。 */
const errorCode = ref<string | null>(null);
const lastResult = ref<ScanResponse | null>(null);
let _controller: AbortController | null = null;

const signalIntervalOptions = SCAN_INTERVAL_OPTIONS;
const executionIntervalOptions: SelectOption[] = SCAN_INTERVAL_OPTIONS.map((item) => ({
  label: item.label,
  value: item.value,
}));
const rollAdjustOptions: SelectOption[] = ROLL_ADJUST_OPTIONS.map((item) => ({
  label: item.label,
  value: item.value,
}));
const rollAdjustCurrentLabel = computed(
  () => rollAdjustLabel(form.rollAdjust) ?? DEFAULT_ROLL_ADJUST,
);

const dateError = computed(() => validateDateRange(form.startDate, form.endDate));
const intervalError = computed(() =>
  validateScanIntervals(form.signalIntervals, form.executionInterval, props.strategyKind),
);
/** 慢执行只提示，不阻断：文案说明等待/重确认/失效丢弃/不承诺立即成交。 */
const slowNotice = computed(() =>
  slowExecutionNotice(form.signalIntervals, form.executionInterval),
);
const candidatePreview = computed(() =>
  buildCandidatePreview(
    form.signalIntervals,
    form.gridRows,
    form.paramValues,
    scanFields.value,
    props.strategyKind,
  ),
);
const candidateLimitError = computed(() => {
  if (candidatePreview.value.count <= MAX_SCAN_CANDIDATES) return null;
  // IR 候选只随网格变化，信号周期不可调。
  const scope = isIr.value ? "网格" : "信号周期或网格";
  return `候选数 ${candidatePreview.value.count} 超过上限 ${MAX_SCAN_CANDIDATES}，请缩小${scope}`;
});
const candidateWarning = computed(() => candidateLimitError.value);

/** 结果计数唯一口径：候选总数 = 成功 + 失败 + 未评估，避免摘要自相矛盾。 */
const resultStats = computed(() => {
  const result = lastResult.value;
  if (!result) return null;
  const success = result.results.length;
  const failed = result.failures.length;
  const notEvaluated = Math.max(0, result.candidate_count - success - failed);
  return {
    success,
    failed,
    notEvaluated,
    allSuccess: failed === 0 && notEvaluated === 0,
  };
});

/** 本次结果是否存在慢执行组合（signal < execution）；快执行时整组 pending “不适用”。 */
const slowPending = computed(() => {
  const result = lastResult.value;
  if (!result) return false;
  return isSlowExecution(result.signal_intervals, result.execution_interval);
});
/** pending 统计：缺失/旧响应返回 null → 页面显示“未记录”，不得用 0 冒充；
 *  已记录但部分字段缺失时由 `pendingStatRows` 补 null，展示为“不适用”。 */
const pendingRows = computed(() => pendingStatRows(lastResult.value?.pending_stats));

const instrumentTree = computed<TreeSelectOption[]>(
  () =>
    buildInstrumentTree(props.instruments, props.liquidityMeta) as unknown as TreeSelectOption[],
);
const liquidityNotice = computed(() => buildLiquidityNotice(props.liquidityMeta));

function _gradeTagType(grade: string): "success" | "warning" | "default" {
  if (grade === "HIGH") return "success";
  if (grade === "MEDIUM") return "warning";
  return "default";
}

/** 与页面现有品种树一致：分组标题原样，散户叶子追加高/中/低徽标。 */
function renderInstrumentLabel({ option }: { option: TreeSelectOption }) {
  const node = option as unknown as InstrumentTreeNode;
  const label = node.hint ? h("span", { title: node.hint }, node.label) : node.label;
  if (!node.grade || node.grade === "UNKNOWN") return label;
  return h("span", { class: "instrument-label" }, [
    label,
    h(
      NTag,
      { size: "tiny", bordered: false, type: _gradeTagType(node.grade) },
      { default: () => node.gradeLabel },
    ),
  ]);
}

function _defaultSignalInterval(): string {
  const candidate = props.defaultSignalInterval;
  return SCAN_INTERVAL_OPTIONS.some((item) => item.value === candidate) ? candidate : "day";
}

function _defaultExecutionInterval(signal: string): string {
  const candidate = props.defaultExecutionInterval;
  return SCAN_INTERVAL_OPTIONS.some((item) => item.value === candidate) ? candidate : signal;
}

function resetForm(): void {
  const signal = _defaultSignalInterval();
  const planned = (props.defaultSignalIntervals ?? []).filter((item) =>
    SCAN_INTERVAL_OPTIONS.some((option) => option.value === item),
  );
  form.symbolKeys = treeKeysFromSymbols(props.defaultSymbols);
  // IR 用 PLAN 完整评估周期列表；CODE 回退单值默认。
  form.signalIntervals = planned.length ? Array.from(new Set(planned)) : [signal];
  form.executionInterval = _defaultExecutionInterval(signal);
  form.paramValues = scanParamDefaults(scanFields.value, props.scanParams);
  form.gridRows = defaultGridRows();
  form.capital = props.defaultCapital;
  form.riskPct = props.defaultRiskPct;
  form.stopMultiplier = props.defaultStopMultiplier;
  form.startDate = null;
  form.endDate = null;
  form.rollAdjust = DEFAULT_ROLL_ADJUST;
  error.value = null;
  errorCode.value = null;
  lastResult.value = null;
  loading.value = false;
  cancelled.value = false;
  view.value = "config";
}

watch(
  () => props.show,
  (show) => {
    if (show) resetForm();
    else cancelScan();
  },
);

/** 打开弹窗、配置/结果互切时把当前滚动容器复位到顶部：
 *  配置视图要能看到筛选/候选组合，结果视图要能看到摘要与第一条结果。 */
watch([() => props.show, view], async ([show]) => {
  if (!show) return;
  await nextTick();
  // n-modal 内容可能延后一帧挂载，ref 为空时再等一拍。
  if (!configScrollEl.value && !resultScrollEl.value) await nextTick();
  const el = view.value === "config" ? configScrollEl.value : resultScrollEl.value;
  if (el) el.scrollTop = 0;
});

function selectAllSymbols(): void {
  form.symbolKeys = treeKeysFromSymbols(props.instruments.map((item) => item.symbol));
}

function clearSymbols(): void {
  form.symbolKeys = [];
}

function paramValue(key: string): number | null {
  const value = form.paramValues[key];
  return value === undefined ? null : value;
}

function setParam(key: string, value: number | null): void {
  form.paramValues = { ...form.paramValues, [key]: value };
}

/** 参数名下拉排除其他行已选参数，避免出现重复网格。 */
function gridKeyOptions(rowIndex: number): SelectOption[] {
  const used = form.gridRows
    .filter((_, index) => index !== rowIndex)
    .map((row) => row.key)
    .filter(Boolean);
  return scanFields.value
    .filter((field) => !used.includes(field.key))
    .map((field) => ({
      label: field.label,
      value: field.key,
    }));
}

function addGridRow(): void {
  if (form.gridRows.length >= 2) return;
  const used = form.gridRows.map((row) => row.key);
  const next =
    scanFields.value.find((field) => !used.includes(field.key)) ?? scanFields.value[0];
  if (!next) return;
  form.gridRows = [...form.gridRows, { key: next.key, values: "" }];
}

function removeGridRow(index: number): void {
  form.gridRows = form.gridRows.filter((_, rowIndex) => rowIndex !== index);
}

function setGridKey(index: number, value: string | number | null): void {
  const row = form.gridRows[index];
  if (row) row.key = value === null ? "" : String(value);
}

function setGridValues(index: number, value: string): void {
  const row = form.gridRows[index];
  if (row) row.values = value;
}

function onStartDateChange(value: string | [string, string] | null): void {
  form.startDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

function onEndDateChange(value: string | [string, string] | null): void {
  form.endDate = Array.isArray(value) ? (value[0] ?? null) : value;
}

function _previewError(): string | null {
  const signals = normalizeSignalIntervals(form.signalIntervals);
  if (noScanFields.value) return "该策略没有可扫描的整数参数";
  const { grid, error: gridError } = buildScanGrid(form.gridRows, scanFields.value);
  if (gridError) return gridError;
  return validateScanGridValues(grid, scanFields.value) ?? (signals.length === 0 ? "请至少选择一个信号周期" : null);
}

async function submit(): Promise<void> {
  if (loading.value) return;
  error.value = null;
  errorCode.value = null;
  if (noScanFields.value) {
    error.value = "该策略没有可扫描的整数参数";
    view.value = "config";
    return;
  }
  const built = buildScanPayload({
    symbols: symbolsFromTreeKeys(form.symbolKeys),
    signalIntervals: form.signalIntervals,
    executionInterval: form.executionInterval,
    params: form.paramValues,
    gridRows: form.gridRows,
    capital: form.capital,
    riskPct: form.riskPct,
    stopMultiplier: form.stopMultiplier,
    startDate: form.startDate,
    endDate: form.endDate,
    rollAdjust: form.rollAdjust,
    strategyId: props.strategyId,
    strategyVersion: props.strategyVersion,
    strategyKind: props.strategyKind,
    fields: scanFields.value,
  });
  if (built.error || !built.payload) {
    // 表单本地校验失败仍留在配置视图，错误贴近字段；不制造“结果”层级。
    error.value = built.error ?? _previewError() ?? "扫描参数无效";
    view.value = "config";
    return;
  }

  // 提交即进入结果视图：等待、成功、部分失败、预检错误都使用同一结果层级。
  view.value = "results";
  cancelled.value = false;
  lastResult.value = null;
  const controller = new AbortController();
  _controller = controller;
  loading.value = true;
  try {
    const result = await scanApi.scan(built.payload, controller.signal);
    lastResult.value = result;
    view.value = "results";
    const stats = resultStats.value;
    if (stats?.allSuccess) {
      message.success(`扫描完成：${stats.success} 组候选全部成功`);
    } else if (stats?.failed) {
      const notEvaluated = stats.notEvaluated
        ? `、未评估 ${stats.notEvaluated} 组`
        : "";
      message.warning(
        `扫描完成：部分成功，成功 ${stats.success} 组、失败 ${stats.failed} 组${notEvaluated}`,
      );
    } else if (stats) {
      message.warning(
        `扫描完成：结果不完整，成功 ${stats.success} 组、未评估 ${stats.notEvaluated} 组`,
      );
    }
  } catch (e) {
    if (e instanceof ApiAbortError || controller.signal.aborted) {
      // 取消只停止前端等待：同步扫描可能仍在后端计算，结果不再回填本弹窗。
      cancelled.value = true;
      view.value = "results";
      message.info("已取消等待参数扫描；后端可能仍在计算");
    } else {
      errorCode.value = e instanceof ScanError ? e.code : null;
      error.value = e instanceof Error ? e.message : "参数扫描失败，请稍后重试";
      view.value = "results";
    }
  } finally {
    if (_controller === controller) {
      _controller = null;
      loading.value = false;
    }
  }
}

function cancelScan(): void {
  _controller?.abort();
}

function backToConfig(): void {
  view.value = "config";
}

/** 结果视图直接重扫当前表单（不丢配置）；仍走 submit 的 in-flight/校验 guard。 */
function rescan(): void {
  void submit();
}

function close(): void {
  cancelScan();
  scanOpen.value = false;
}

function onShow(value: boolean): void {
  if (!value) cancelScan();
}
</script>

<template>
  <n-modal
    v-model:show="scanOpen"
    preset="card"
    title="参数扫描"
    :style="{ width: '720px', maxWidth: '94vw', height: 'min(88vh, 860px)' }"
    :content-style="{
      padding: '0',
      overflow: 'hidden',
      display: 'flex',
      flexDirection: 'column',
      minHeight: '0',
    }"
    data-testid="backtest-scan-modal"
    @update:show="onShow"
  >
    <!-- 配置视图：只放表单；结果不再挂在此处尾部。 -->
    <div
      v-if="view === 'config'"
      ref="configScrollEl"
      class="scan-scroll scan-scroll--config"
      data-testid="backtest-scan-scroll"
    >
    <div data-testid="backtest-scan-config-view">
    <n-alert v-if="error" type="error" :bordered="false" class="page-alert" data-testid="backtest-scan-error">
      <div>{{ error }}</div>
      <div v-if="errorCode" class="scan-error-next">
        下一步：调整回测区间（扩大区间）、信号/执行周期或品种后重试。
      </div>
    </n-alert>
    <n-alert
      v-if="noScanFields"
      type="warning"
      :bordered="false"
      class="page-alert"
      data-testid="backtest-scan-no-params"
    >
      该策略没有可扫描的整数参数，请先在策略库为最新版本定义整数参数后再扫描。
    </n-alert>
    <n-alert
      v-if="isIr"
      type="info"
      :bordered="false"
      class="page-alert"
      data-testid="backtest-scan-ir-plan-locked"
    >
      IR 扫描按策略 PLAN 固定品种与周期，表单不可修改；参数网格仍来自最新版本 schema。
    </n-alert>
    <n-form label-placement="top" size="small">
      <n-form-item label="品种" required>
        <div class="field-block">
          <n-tree-select
            v-model:value="form.symbolKeys"
            :options="instrumentTree"
            :render-label="renderInstrumentLabel"
            multiple
            checkable
            check-strategy="child"
            default-expand-all
            filterable
            :loading="props.instrumentsLoading"
            :disabled="isIr"
            placeholder="按交易所门槛 / 散户可做分组选择品种"
            data-testid="backtest-scan-instruments"
            style="width: 100%"
          />
          <div class="scan-symbol-actions">
            <n-space :size="6">
              <n-button size="tiny" :disabled="isIr" data-testid="backtest-scan-symbols-all" @click="selectAllSymbols">全选</n-button>
              <n-button size="tiny" :disabled="isIr" data-testid="backtest-scan-symbols-clear" @click="clearSymbols">清空</n-button>
            </n-space>
            <span class="field-hint">已选 {{ form.symbolKeys.length }} 个；至少选择 1 个</span>
          </div>
          <div v-if="props.instrumentsError" class="field-error">
            {{ props.instrumentsError }}
            <n-button size="tiny" tertiary @click="emit('retry-instruments')">重试</n-button>
          </div>
          <n-alert
            v-if="liquidityNotice"
            type="warning"
            :bordered="false"
            closable
            class="liquidity-notice"
            data-testid="backtest-scan-liquidity-notice"
          >
            {{ liquidityNotice }}
          </n-alert>
        </div>
      </n-form-item>

      <n-form-item label="信号周期（多选，1–4 个）" required>
        <div class="field-block">
          <n-checkbox-group
            v-model:value="form.signalIntervals"
            :disabled="isIr"
            data-testid="backtest-scan-signal-intervals"
          >
            <div class="scan-interval-options">
              <n-checkbox
                v-for="item in signalIntervalOptions"
                :key="item.value"
                :value="item.value"
                :label="item.label"
                :disabled="isIr"
                :data-testid="`backtest-scan-signal-${item.value}`"
              />
            </div>
          </n-checkbox-group>
          <div v-if="intervalError" class="field-error" data-testid="backtest-scan-interval-error">
            {{ intervalError }}
          </div>
          <div v-else class="field-hint">
            {{ isIr
              ? "候选 = 参数网格组合；IR 无信号周期维度，周期按 PLAN 固定。"
              : "候选 = 信号周期 × 参数网格；执行周期真实参与成交。" }}
          </div>
        </div>
      </n-form-item>

      <n-form-item label="执行周期（单值，真实参与成交）" required>
        <div class="field-block">
          <n-select
            v-model:value="form.executionInterval"
            :options="executionIntervalOptions"
            :disabled="isIr"
            placeholder="选择执行周期"
            data-testid="backtest-scan-execution-interval"
          />
          <div class="field-hint">
            {{ isIr
              ? "执行周期来自策略 PLAN，不可修改。"
              : "执行周期可快于或慢于信号周期；慢执行由后端在下一根执行 bar open 前重确认后成交。" }}
          </div>
        </div>
      </n-form-item>

      <n-form-item v-if="!isIr" label="复权方式">
        <div class="field-block">
          <n-select
            v-model:value="form.rollAdjust"
            :options="rollAdjustOptions"
            data-testid="backtest-scan-roll-adjust"
          />
          <div class="field-hint">
            换月时调整历史价格：比例复权保持收益率连续（默认），价差复权保持点数差，不复权使用原始价格。
          </div>
          <div class="field-hint" data-testid="backtest-scan-roll-adjust-current">
            当前：{{ rollAdjustCurrentLabel }}
          </div>
        </div>
      </n-form-item>
      <n-form-item v-else label="复权方式">
        <div class="field-block">
          <div class="field-hint" data-testid="backtest-scan-roll-adjust-ir-note">
            IR 扫描不适用复权，内部固定不复权（roll_adjust=none）。
          </div>
        </div>
      </n-form-item>

      <n-alert
        v-if="slowNotice && !isIr"
        type="info"
        :bordered="false"
        class="page-alert scan-slow-notice"
        data-testid="backtest-scan-slow-execution-notice"
      >
        {{ slowNotice }}
      </n-alert>

      <n-form-item label="候选组合">
        <div class="field-block">
          <div class="candidate-box">
            <div class="candidate-head">
              <span class="candidate-count num" data-testid="backtest-scan-candidate-count">
                候选 {{ candidatePreview.count }} 组
              </span>
              <span class="field-hint">上限 {{ MAX_SCAN_CANDIDATES }} 组</span>
            </div>
            <div v-if="candidatePreview.labels.length" class="candidate-labels" data-testid="backtest-scan-candidate-preview">
              <span v-for="label in candidatePreview.labels" :key="label" class="candidate-chip num">{{ label }}</span>
              <span v-if="candidatePreview.count > candidatePreview.labels.length" class="candidate-more">
                …共 {{ candidatePreview.count }} 组
              </span>
            </div>
            <div v-else class="field-hint">填写信号周期与扫描网格后显示候选组合。</div>
            <div v-if="candidateWarning" class="field-error" data-testid="backtest-scan-candidate-error">
              {{ candidateWarning }}
            </div>
          </div>
        </div>
      </n-form-item>

      <n-form-item label="回测区间（可选）">
        <div class="field-block">
          <div class="date-range">
            <n-date-picker
              :formatted-value="form.startDate"
              type="date"
              value-format="yyyy-MM-dd"
              placeholder="开始日期"
              clearable
              style="width: 100%"
              data-testid="backtest-scan-start-date"
              @update:formatted-value="onStartDateChange"
            />
            <span class="date-sep">至</span>
            <n-date-picker
              :formatted-value="form.endDate"
              type="date"
              value-format="yyyy-MM-dd"
              placeholder="结束日期"
              clearable
              style="width: 100%"
              data-testid="backtest-scan-end-date"
              @update:formatted-value="onEndDateChange"
            />
          </div>
          <div v-if="dateError" class="field-error" data-testid="backtest-scan-date-error">{{ dateError }}</div>
          <div v-else class="field-hint">不填则扫描全部历史；按自然日含起止，格式 YYYY-MM-DD。</div>
        </div>
      </n-form-item>

      <n-form-item label="基础参数">
        <div class="field-block">
          <div class="scan-param-grid">
            <div v-for="field in scanFields" :key="field.key" class="scan-param-item">
              <span class="scan-param-label">{{ field.label }}</span>
              <n-input-number
                :value="paramValue(field.key)"
                :min="field.min ?? undefined"
                :max="field.max ?? undefined"
                :step="1"
                :precision="0"
                style="width: 100%"
                :data-testid="`backtest-scan-param-${field.key}`"
                @update:value="(value: number | null) => setParam(field.key, value)"
              />
            </div>
          </div>
          <div class="field-hint">初值取自策略最新版本参数与 schema；缺失时用默认值。</div>
        </div>
      </n-form-item>

      <n-form-item label="扫描网格（最多 2 个参数）">
        <div class="field-block">
          <div
            v-for="(row, index) in form.gridRows"
            :key="index"
            class="scan-grid-row"
            data-testid="backtest-scan-grid-row"
          >
            <n-select
              :value="row.key"
              :options="gridKeyOptions(index)"
              placeholder="参数名"
              :data-testid="`backtest-scan-grid-key-${index}`"
              @update:value="(value: string | number | null) => setGridKey(index, value)"
            />
            <n-input
              :value="row.values"
              placeholder="值列表，如 5, 10, 20"
              :data-testid="`backtest-scan-grid-values-${index}`"
              @update:value="(value: string) => setGridValues(index, value)"
            />
            <n-button
              size="tiny"
              quaternary
              :disabled="form.gridRows.length <= 1"
              :data-testid="`backtest-scan-grid-remove-${index}`"
              @click="removeGridRow(index)"
            >
              删除
            </n-button>
          </div>
          <div class="scan-grid-actions">
            <n-button
              size="tiny"
              :disabled="noScanFields || form.gridRows.length >= 2"
              data-testid="backtest-scan-grid-add"
              @click="addGridRow"
            >
              + 添加参数
            </n-button>
            <span class="field-hint">值用逗号/空格分隔整数（含 0/负数，按参数范围校验）；不接受 JSON 文本。</span>
          </div>
        </div>
      </n-form-item>

      <n-form-item label="初始资金 / 风险 / 止损">
        <n-space>
          <n-input v-model:value="form.capital" style="width: 130px" data-testid="backtest-scan-capital" />
          <n-input v-model:value="form.riskPct" style="width: 100px" data-testid="backtest-scan-risk" />
          <n-input v-model:value="form.stopMultiplier" style="width: 100px" data-testid="backtest-scan-stop" />
        </n-space>
      </n-form-item>
    </n-form>

    <div v-if="lastResult" class="scan-config-result-link">
      <n-button
        size="tiny"
        tertiary
        data-testid="backtest-scan-view-results"
        @click="view = 'results'"
      >
        查看上次扫描结果
      </n-button>
    </div>
    </div>
    </div>

    <!-- 结果视图：独立标题 + 固定头部；等待/成功/部分失败/预检错误均在此层级。 -->
    <div v-else class="scan-result-view" data-testid="backtest-scan-results-view">
      <div class="scan-result-head">
        <div class="scan-result-head-row">
          <div class="scan-result-heading">
            <div class="scan-result-title">扫描结果</div>
            <div class="scan-result-sub">
              <template v-if="loading">正在等待后端返回同步扫描结果…</template>
              <template v-else-if="error">预检或扫描失败，未产生结果</template>
              <template v-else-if="cancelled">已取消等待，后端可能仍在计算</template>
              <template v-else-if="lastResult">本次扫描的候选结果与失败明细</template>
            </div>
          </div>
          <n-button
            size="small"
            secondary
            data-testid="backtest-scan-back"
            @click="backToConfig"
          >
            返回配置
          </n-button>
        </div>
        <div v-if="lastResult && resultStats" class="scan-summary num" data-testid="backtest-scan-summary">
          执行周期 {{ lastResult.execution_interval }} · 信号周期
          {{ lastResult.signal_intervals.join(" / ") }} · 候选 {{ lastResult.candidate_count }} 组 ·
          成功 {{ resultStats.success }} · 失败 {{ resultStats.failed }}
          <span v-if="resultStats.notEvaluated"> · 未评估 {{ resultStats.notEvaluated }}</span>
          <span v-if="resultStats.failed" class="scan-partial">（部分成功，含失败候选）</span>
        </div>
        <div
          v-if="isIr && lastResult"
          class="field-hint scan-ir-result-note"
          data-testid="backtest-scan-ir-result-note"
        >
          实际评估周期以 PLAN / 顶层 signal_intervals 为准；结果行展示最短评估周期。
        </div>
        <n-alert
          v-if="error"
          type="error"
          :bordered="false"
          class="page-alert scan-result-alert"
          data-testid="backtest-scan-error"
        >
          <div>{{ error }}</div>
          <div class="scan-error-next">
            <template v-if="errorCode">
              下一步：调整回测区间（扩大区间）、信号/执行周期或品种后重试。
            </template>
            <template v-else>下一步：返回配置调整参数后重试。</template>
          </div>
        </n-alert>
        <div v-if="cancelled && !loading" class="scan-cancelled" data-testid="backtest-scan-cancelled">
          已取消等待；后端同步计算可能仍在继续，重新扫描会发起新的请求。
        </div>
      </div>
      <div
        ref="resultScrollEl"
        class="scan-scroll scan-scroll--results"
        data-testid="backtest-scan-scroll"
      >
        <n-spin :show="loading">
          <div v-if="loading" class="scan-loading-hint" data-testid="backtest-scan-loading">
            扫描进行中：参数组合较多时会同步计算；可取消等待，后端可能继续计算。
          </div>
          <template v-else-if="lastResult">
            <div
              class="scan-pending"
              :class="{ 'scan-pending--na': !slowPending }"
              data-testid="backtest-scan-pending-stats"
            >
              <div class="scan-pending-head">
                <n-tooltip trigger="hover" placement="top">
                  <template #trigger>
                    <span class="scan-pending-title scan-pending-title--help">
                      {{ PENDING_STATS_TITLE }}
                    </span>
                  </template>
                  <div class="scan-pending-tooltip">{{ PENDING_STATS_TOOLTIP }}</div>
                </n-tooltip>
                <span
                  v-if="!slowPending"
                  class="field-hint"
                  data-testid="backtest-scan-pending-not-applicable"
                >
                  不适用（本次无慢执行组合）
                </span>
                <span
                  v-else-if="!pendingRows"
                  class="field-hint"
                  data-testid="backtest-scan-pending-missing"
                >
                  未记录（旧扫描响应未包含待成交统计）
                </span>
              </div>
              <div v-if="slowPending && pendingRows" class="scan-pending-grid">
                <span
                  v-for="row in pendingRows"
                  :key="row.key"
                  class="scan-pending-item num"
                  :class="{ 'is-zero': row.value === 0, 'is-missing': row.value === null }"
                  :data-testid="`backtest-scan-pending-${row.key}`"
                >
                  <span class="scan-pending-label">{{ row.label }}</span>
                  <span class="scan-pending-value">{{ row.value === null ? "不适用" : row.value }}</span>
                </span>
              </div>
            </div>
            <div v-if="lastResult.results.length" class="scan-table">
              <div class="scan-row scan-head">
                <span>信号 → 执行</span><span>参数</span><span>总收益 %</span><span>最大回撤 %</span><span>夏普</span><span>交易</span>
              </div>
              <div
                v-for="row in lastResult.results"
                :key="row.candidate_index"
                class="scan-row num"
                data-testid="backtest-scan-result-row"
              >
                <span class="scan-period">{{ row.signal_interval }} → {{ row.execution_interval }}</span>
                <span>{{ Object.entries(row.params).map(([k, v]) => `${k}=${v}`).join(" · ") }}</span>
                <span :class="changeClass(Number(row.total_return_pct))">{{ fmt(row.total_return_pct) }}</span>
                <span class="text-down">{{ fmt(row.max_drawdown_pct) }}</span>
                <span>{{ fmt(row.sharpe, 3) }}</span>
                <span>{{ row.round_trips }}</span>
              </div>
            </div>
            <div v-else class="scan-hint">本次扫描没有成功的候选结果。</div>
            <div v-if="lastResult.failures.length" class="scan-failures" data-testid="backtest-scan-failures">
              <div class="scan-failures-title">失败候选 {{ lastResult.failures.length }} 个</div>
              <div
                v-for="row in lastResult.failures"
                :key="`fail-${row.candidate_index}`"
                class="scan-failure-row num"
              >
                <span class="scan-period">{{ row.signal_interval }} → {{ row.execution_interval }}</span>
                <span>{{ Object.entries(row.params).map(([k, v]) => `${k}=${v}`).join(" · ") }}</span>
                <span class="scan-failure-message">{{ row.message }}</span>
              </div>
              <div class="scan-failure-next" data-testid="backtest-scan-failure-next">
                下一步：调整回测区间（扩大区间）、信号/执行周期或品种后重试；仅个别参数失败时可缩小网格重扫。
              </div>
            </div>
            <n-alert
              v-if="resultStats?.notEvaluated"
              type="warning"
              :bordered="false"
              class="page-alert scan-not-evaluated"
              data-testid="backtest-scan-not-evaluated"
            >
              还有 {{ resultStats.notEvaluated }} 组候选未评估（可能因任务中断或取消）；请重新扫描以查看全部候选结果。
            </n-alert>
          </template>
          <div v-else-if="error" class="scan-hint" data-testid="backtest-scan-back-hint">
            预检未通过，请返回配置修改参数后重试。
          </div>
          <div v-else-if="cancelled" class="scan-hint" data-testid="backtest-scan-cancelled-hint">
            已取消等待；可返回配置修改，或直接重新扫描。
          </div>
          <div v-else class="scan-hint">
            填写网格后点击“开始扫描”；参数组合较多时会同步计算，请等待返回。
          </div>
        </n-spin>
      </div>
    </div>

    <template #footer>
      <n-space justify="end">
        <n-button size="small" data-testid="backtest-scan-close" @click="close">关闭</n-button>
        <template v-if="view === 'config'">
          <n-button
            size="small"
            type="primary"
            :disabled="noScanFields"
            data-testid="backtest-scan-submit"
            @click="submit"
          >
            开始扫描
          </n-button>
        </template>
        <template v-else>
          <n-button
            v-if="loading"
            size="small"
            type="error"
            data-testid="backtest-scan-cancel"
            @click="cancelScan"
          >
            取消扫描
          </n-button>
          <n-button
            v-else-if="lastResult"
            size="small"
            type="primary"
            data-testid="backtest-scan-rescan"
            @click="rescan"
          >
            重新扫描
          </n-button>
          <n-button
            v-else
            size="small"
            type="primary"
            data-testid="backtest-scan-back-footer"
            @click="backToConfig"
          >
            返回配置修改
          </n-button>
        </template>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
/* 两视图各自独立滚动：弹窗固定高度，content 为 flex 容器，滚动区吃掉剩余空间，
 *  footer 在滚动区之外，1280×720 / 760×900 / 1440×900 都不会覆盖正文或把内容裁掉。 */
.scan-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 4px 24px 10px;
}
.scan-scroll--results {
  padding-top: 10px;
}
.scan-result-view { display: flex; flex: 1 1 auto; flex-direction: column; min-height: 0; }
.scan-result-head {
  flex: 0 0 auto;
  padding: 10px 24px 10px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border);
}
.scan-result-head-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.scan-result-heading { min-width: 0; }
.scan-result-title { font-size: 14px; font-weight: 600; color: var(--text-primary); }
.scan-result-sub { margin-top: 2px; font-size: 11px; color: var(--text-tertiary); }
.scan-result-alert { margin-top: 8px; }
.scan-cancelled { margin-top: 8px; font-size: 11px; color: var(--warn); }
.scan-config-result-link { display: flex; justify-content: flex-start; padding: 2px 0 4px; }
.scan-loading-hint { padding: 18px 0; color: var(--text-secondary); font-size: 12px; }
.page-alert { margin-bottom: 10px; }
.scan-error-next { margin-top: 6px; font-size: 11px; color: var(--text-secondary); }
.field-block { width: 100%; }
.field-hint { margin-top: 4px; font-size: 11px; color: var(--text-tertiary); }
.field-error { margin-top: 4px; font-size: 11px; color: var(--danger, #f0304a); display: flex; align-items: center; gap: 8px; }
.date-range { display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: center; gap: 8px; }
.date-sep { font-size: 12px; color: var(--text-tertiary); }
.liquidity-notice { margin-top: 6px; }
.instrument-label { display: inline-flex; align-items: center; gap: 6px; }
.scan-symbol-actions { display: flex; align-items: center; gap: 10px; margin-top: 6px; flex-wrap: wrap; }
.scan-interval-options { display: flex; flex-wrap: wrap; gap: 6px 14px; }
.scan-param-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.scan-param-label { display: block; margin-bottom: 4px; font-size: 11px; color: var(--text-tertiary); }
.scan-grid-row { display: grid; grid-template-columns: 140px minmax(0, 1fr) auto; gap: 8px; align-items: center; margin-bottom: 6px; }
.scan-grid-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.candidate-box { padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-hover); }
.candidate-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.candidate-count { font-size: 12px; font-weight: 600; }
.candidate-labels { display: flex; flex-wrap: wrap; gap: 4px 8px; margin-top: 6px; }
.candidate-chip { padding: 1px 6px; border: 1px solid var(--border); border-radius: 4px; font-size: 11px; color: var(--text-secondary); }
.candidate-more { font-size: 11px; color: var(--text-tertiary); }
.scan-summary { padding: 8px 0 6px; font-size: 12px; color: var(--text-secondary); }
.scan-ir-result-note { margin: 0 0 6px; }
.scan-partial { color: var(--warn); }
.scan-slow-notice { margin: 0 0 10px; }
.scan-pending { padding: 8px 10px; margin-bottom: 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-hover); }
.scan-pending--na { padding: 7px 10px; }
.scan-pending-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.scan-pending-title { font-size: 12px; font-weight: 600; }
.scan-pending-title--help { border-bottom: 1px dotted var(--text-tertiary); cursor: help; }
.scan-pending-tooltip { max-width: 320px; line-height: 1.5; }
.scan-pending-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(96px, 1fr)); gap: 4px 10px; margin-top: 6px; }
.scan-pending-item { display: inline-flex; align-items: baseline; gap: 6px; font-size: 11px; color: var(--text-secondary); }
.scan-pending-label { color: var(--text-tertiary); }
.scan-pending-value { font-weight: 600; color: var(--text-primary); }
/* 0 与缺失都不代表“有活动”：统一置灰，避免被读成成功/异常。 */
.scan-pending-item.is-zero .scan-pending-value { color: var(--text-tertiary); font-weight: 500; }
.scan-pending-item.is-missing { color: var(--text-tertiary); }
.scan-pending-item.is-missing .scan-pending-value { color: var(--text-tertiary); font-weight: 500; }
.scan-table, .scan-failures { overflow-x: auto; }
.scan-row { display: grid; grid-template-columns: minmax(100px, 1fr) minmax(200px, 1.8fr) repeat(4, minmax(70px, 1fr)); gap: 8px; padding: 8px 4px; border-bottom: 1px solid var(--border); font-size: 12px; align-items: center; min-width: 640px; }
.scan-head { color: var(--text-tertiary); font-size: 11px; }
.scan-period { white-space: nowrap; }
.scan-failures { margin-top: 10px; border-top: 1px solid var(--border); }
.scan-failures-title { padding: 8px 4px 0; font-size: 12px; color: var(--warn); }
.scan-failure-row { display: grid; grid-template-columns: minmax(100px, 1fr) minmax(200px, 1.8fr) minmax(180px, 2fr); gap: 8px; padding: 7px 4px; border-bottom: 1px solid var(--border); font-size: 12px; min-width: 520px; }
.scan-failure-message { color: var(--danger, #f0304a); }
.scan-failure-next { padding: 8px 4px 2px; font-size: 11px; color: var(--text-tertiary); }
.scan-not-evaluated { margin-top: 10px; }
.scan-hint { padding: 18px 0; color: var(--text-tertiary); font-size: 12px; }
@media (max-width: 760px) {
  .scan-scroll { padding: 4px 14px 10px; }
  .scan-result-head { padding: 10px 14px; }
  .scan-param-grid { grid-template-columns: minmax(0, 1fr); }
  .scan-grid-row { grid-template-columns: minmax(0, 1fr); }
}
</style>
