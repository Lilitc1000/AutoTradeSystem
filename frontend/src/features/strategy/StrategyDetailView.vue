<script setup lang="ts">
/** 策略详情（S-08）：左侧历史版本、中间代码/参数编辑、右侧检查/保存/启停 + R-10 风控。
 *
 *  契约：`GET /api/strategies/{id}`（C11）、版本切换/删除（C12/C13）、
 *  批量启停（C15）、删除策略（C14）；R-10 配置随版本 `params.risk` 保存。
 *  - 列表/详情分离：本页只负责单个策略，列表页在 `StrategiesView.vue`。
 *  - 运行中（任一实例 STARTING/RECOVERING/RUNNING）禁止编辑/切换/删除版本；
 *    `risk_editable=false` 时风控只读并提示“停止实例后可修改”。
 *  - 保存/校验失败只在表单内展示中文文案，不显示 API 原文。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NDivider,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from "naive-ui";
import {
  StrategyApiError,
  strategiesApi,
  type DryRunErrorItem,
  type StrategyDetail,
  type StrategyDryRunDraftInput,
  type StrategyInstance,
  type StrategyLogItem,
  type StrategyVersion,
  type StrategyVersionPayload,
} from "../../api/strategies";
import RiskLimitForm from "./components/RiskLimitForm.vue";
import InstanceStatePanel from "./components/InstanceStatePanel.vue";
import RollPlanTag from "../../components/RollPlanTag.vue";
import CodeEditor from "./components/CodeEditor.vue";
import StrategyParamForm from "./components/StrategyParamForm.vue";
import { ApiAbortError } from "../../api/client";
import { backtestApi, type BacktestRunSummary } from "../../api/backtest";
import {
  cooldownText,
  irActionLabels,
  irActionText,
  irConditionText,
  irStateTransitions,
  planSourceText,
  TIMEFRAME_LABEL,
  type IrDisplayAction,
} from "../../lib/strategy_ir";
import { backtestStatusLabel } from "../../lib/status_text";
import { boundAccountDisplay } from "../../lib/strategyBinding";
import { humanizePendingText, strategyInstanceStatusLabel } from "../../lib/status_text";
import { errorText } from "../../lib/errors";
import { buildParamFields, validateParamField } from "../../lib/paramsSchema";
import {
  actionLabel,
  actionStatusLabel,
  dryRunErrorInfo,
  dryRunErrorsNextStep,
  isDryRunFailure,
  layerLabel,
  layerStateText,
  operationErrorMessage,
  reportFromResponse,
  sampleText,
  verdictLabel,
  verdictTagType,
  type DryRunReport,
} from "../../lib/strategy_dry_run";
import {
  riskConfigErrorText,
  riskFormFromLimits,
  riskFormFromParams,
  riskPayload,
  validateRiskForm,
  type RiskFormValue,
} from "../../lib/risk_limits";
import {
  instancesOf,
  isActiveInstanceStatus,
  runStateLabel,
  runStateOf,
  strategySummaryText,
  type StrategyRunState,
} from "../../lib/strategy_display";
import { useAuthStore } from "../../stores/auth";
import { useTradeAccountsStore } from "../../stores/tradeAccounts";
import { useActiveRollsStore } from "../../stores/activeRolls";
import { rollsPath } from "../../lib/roll_marks";
import type { RollPlanView } from "../../api/rolls";

const route = useRoute();
const router = useRouter();
const message = useMessage();
const auth = useAuthStore();
const tradeAccounts = useTradeAccountsStore();
const rolls = useActiveRollsStore();

const strategyId = computed(() => String(route.params.strategyId ?? ""));
const loading = ref(false);
const error = ref<string | null>(null);
const detail = ref<StrategyDetail | null>(null);
const instances = ref<StrategyInstance[]>([]);
const selectedVersion = ref<number | null>(null);
const editorTab = ref<"rules" | "params" | "code" | "monitor" | "backtest">("rules");

const editor = reactive({
  code: "",
  changelog: "",
  paramValues: {} as Record<string, unknown>,
});
const riskForm = ref<RiskFormValue>(riskFormFromParams(null));
const formError = ref<string | null>(null);
const riskError = ref<string | null>(null);
/** 运行检查（R-09）：结果面板与错误状态；请求中 busy='check'，可主动取消。 */
const dryRunReport = ref<DryRunReport | null>(null);
const dryRunErrorText = ref<string | null>(null);
const dryRunHint = ref<string | null>(null);
let _dryRunController: AbortController | null = null;
/** 运行检查请求代次：切换策略/版本、重载编辑器、刷新详情和卸载时递增，
 *  旧请求迟到时不得写回 dryRunReport/error/hint/busy（reviewer：在途响应覆盖新页面）。 */
let _dryRunEpoch = 0;
const actionError = ref<string | null>(null);
const instanceError = ref<string | null>(null);
const logsError = ref<string | null>(null);
const busy = ref<"" | "check" | "save" | "switch" | "delete" | "delete-strategy" | "start" | "stop">("");

/** 破坏性操作统一确认弹窗（禁止 window.confirm）。 */
interface ConfirmState {
  kind: "switch" | "delete-version" | "delete-strategy" | "stop-instance" | "stop-all";
  title: string;
  version: number | null;
  /** 停止单实例时的目标；其他操作不用。 */
  instanceId?: string | null;
  confirmText: string;
}
const confirmState = ref<ConfirmState | null>(null);
const confirmBusy = ref(false);
const confirmError = ref<string | null>(null);

/* ---------------- 版本/运行态 ---------------- */

const versions = computed(() => detail.value?.versions ?? []);
const currentVersion = computed(() => {
  const explicit = detail.value?.current_version;
  if (explicit !== null && explicit !== undefined) return explicit;
  return versions.value[versions.value.length - 1]?.version ?? null;
});
const selected = computed(
  () =>
    versions.value.find((item) => item.version === selectedVersion.value) ??
    versions.value.find((item) => item.version === currentVersion.value) ??
    null,
);
const strategyInstances = computed(() =>
  instancesOf(instances.value, detail.value?.id),
);
const summary = computed(() =>
  runStateOf(detail.value?.instance_summary, strategyInstances.value),
);
const running = computed(
  () => detail.value?.risk_editable === false || summary.value.running > 0,
);
const riskEditable = computed(() => detail.value?.risk_editable ?? !running.value);
// B8-D：IR/CODE 可保存新版本（新契约必须带 PLAN）；LEGACY 只读，运行中只读。
// 写权限由后端按归属/配额判定（看不到策略即 404）；前端只做运行态只读门禁。
const canModifyVersion = computed(() => !running.value && !legacy.value);
const summaryText = computed(() =>
  strategySummaryText(detail.value?.universe, strategyInstances.value),
);

/* ---------------- B8：规则/契约展示 ---------------- */

const kind = computed(() => detail.value?.kind ?? "LEGACY");
const legacy = computed(() => detail.value?.runnable === false || kind.value === "LEGACY");
const kindLabel = computed(() => {
  if (kind.value === "IR") return "IR 规则";
  if (kind.value === "CODE") return "自定义代码";
  return "历史策略";
});
const planSource = computed(() => planSourceText(detail.value?.plan_source));
const ruleChain = computed(() => {
  const chain = detail.value?.rule_chain ?? [];
  if (chain.length) return chain;
  return (detail.value?.rules ?? []).map((rule) => rule.chain).filter((item): item is string => Boolean(item));
});
const irRules = computed<Record<string, unknown>[]>(() => {
  const raw = detail.value?.ir?.rules;
  return Array.isArray(raw)
    ? raw.filter((item): item is Record<string, unknown> => typeof item === "object" && item !== null)
    : [];
});
const ruleCards = computed(() => detail.value?.rules ?? []);

function irRuleOf(ruleId: string): Record<string, unknown> | null {
  return irRules.value.find((item) => String(item.id ?? "") === ruleId) ?? null;
}

function irActions(rule: Record<string, unknown> | null): IrDisplayAction[] {
  if (!rule || !Array.isArray(rule.actions)) return [];
  return rule.actions.map(irActionText);
}

function irConditions(rule: Record<string, unknown> | null): string {
  return rule ? irConditionText(rule.conditions) : "—";
}

function irTimeframes(rule: Record<string, unknown> | null): string {
  if (!rule || !Array.isArray(rule.timeframes)) return "—";
  return rule.timeframes.map(String).join(" / ");
}

function irEvaluateOn(rule: Record<string, unknown> | null): string {
  if (!rule || !Array.isArray(rule.evaluate_on)) return "—";
  return rule.evaluate_on.map(String).join(" / ");
}

function irExecution(rule: Record<string, unknown> | null): string {
  const execution = rule?.execution;
  if (!execution || typeof execution !== "object") return "—";
  const mode = String((execution as Record<string, unknown>).mode ?? "");
  return mode === "next_open" ? "下一根开盘执行（next_open）" : mode || "—";
}

function irCooldown(rule: Record<string, unknown> | null): string {
  return cooldownText(rule?.cooldown);
}

/** 规则摘要只给动作类型；用完整 IR 回填 lots 等细节，与状态机表格文案一致。
 *  IR 缺失（CODE/LEGACY）时安全降级，仍不得把 undefined 渲染给用户。 */
function actionLabels(types: string[], rule: Record<string, unknown> | null): string {
  if (!types.length) return "—";
  return irActionLabels(rule, types).join(" / ");
}

/* ---------------- B8：该策略历史回测 ---------------- */
const executionText = computed(() => {
  const execution = detail.value?.plan?.timeframes?.execution;
  if (!execution) return "";
  return `${execution} 下一根开盘执行（next_open）· 不设等待根数`;
});

const backtestRuns = ref<BacktestRunSummary[]>([]);
const backtestLoading = ref(false);
const backtestError = ref<string | null>(null);
let _backtestSeq = 0;

async function loadBacktestRuns() {
  if (!detail.value) return;
  const seq = ++_backtestSeq;
  backtestLoading.value = true;
  backtestError.value = null;
  try {
    const resp = await backtestApi.runs({ limit: 200 });
    if (seq !== _backtestSeq) return;
    backtestRuns.value = resp.runs.filter((run) => run.strategy_id === detail.value?.strategy_id);
  } catch (e) {
    if (seq !== _backtestSeq) return;
    backtestRuns.value = [];
    backtestError.value = errorText(e, "该策略回测记录加载失败");
  } finally {
    if (seq === _backtestSeq) backtestLoading.value = false;
  }
}

function onEditorTab(value: string | number) {
  if (String(value) === "backtest") void loadBacktestRuns();
}

function openBacktest(runId: string) {
  void router.push({ name: "backtest-detail", params: { runId } });
}

function backtestTime(value: string | null | undefined): string {
  return fmtTime(value);
}

/* ---------------- 编辑态 ---------------- */

/** 版本 schema 只读对象（R-03）：不再经过 `schemaText` JSON 字符串解析，
 *  结构化对象直接驱动参数表单与保存 payload；页面上没有 schema JSON 编辑入口。 */
const schemaObject = computed<Record<string, unknown>>(
  () => selected.value?.params_schema ?? {},
);
const paramFields = computed(() => buildParamFields(schemaObject.value));

/** 表单值 = 版本 params 基底 + 用户编辑覆盖（含 schema 默认值）。
 *  不能复用 `buildParamValues`：它把空字符串当成“未填”回退基值，用户清空文本后
 *  无法看到空值/内联错误；提交值与显示值必须一致。 */
const paramFormValues = computed<Record<string, unknown>>(() => {
  const out: Record<string, unknown> = { ...(selected.value?.params ?? {}) };
  for (const field of paramFields.value) {
    if (Object.prototype.hasOwnProperty.call(editor.paramValues, field.key)) {
      out[field.key] = editor.paramValues[field.key];
    } else if (out[field.key] === undefined && field.defaultValue !== undefined) {
      out[field.key] = field.defaultValue;
    }
  }
  return out;
});

/** 字段级内联错误；只有用户改过该字段或尝试保存后才展示，避免初始全红。 */
const paramTouched = ref<Set<string>>(new Set());
const paramSubmitAttempted = ref(false);
const paramAllErrors = computed<Record<string, string>>(() => {
  const out: Record<string, string> = {};
  for (const field of paramFields.value) {
    const message = validateParamField(field, paramFormValues.value[field.key]);
    if (message) out[field.key] = message;
  }
  return out;
});
const paramVisibleErrors = computed<Record<string, string | null>>(() => {
  const out: Record<string, string | null> = {};
  for (const [key, message] of Object.entries(paramAllErrors.value)) {
    if (paramSubmitAttempted.value || paramTouched.value.has(key)) out[key] = message;
  }
  return out;
});

function loadEditor() {
  // 版本/策略内容变化后，在途运行检查对应的是旧草稿，必须作废而不是回填新页面。
  _invalidateDryRun();
  const version = selected.value;
  formError.value = null;
  riskError.value = null;
  dryRunReport.value = null;
  dryRunErrorText.value = null;
  dryRunHint.value = null;
  paramTouched.value = new Set();
  paramSubmitAttempted.value = false;
  if (!version) {
    editor.code = "";
    editor.paramValues = {};
    editor.changelog = "";
    riskForm.value = riskFormFromParams(null);
    return;
  }
  editor.code = version.code ?? "";
  editor.changelog = "";
  editor.paramValues = {};
  const isCurrent = version.version === currentVersion.value;
  riskForm.value =
    isCurrent && detail.value?.risk_limits
      ? riskFormFromLimits(detail.value.risk_limits)
      : riskFormFromParams(version.params);
}

function applyDetail(next: StrategyDetail, preferred?: number | null) {
  detail.value = next;
  const target =
    preferred ?? next.current_version ?? next.versions[next.versions.length - 1]?.version ?? null;
  selectedVersion.value = next.versions.some((item) => item.version === target)
    ? target
    : (next.versions[next.versions.length - 1]?.version ?? null);
  loadEditor();
}

function selectVersion(version: number) {
  if (selectedVersion.value === version) return;
  selectedVersion.value = version;
  loadEditor();
}

function setFieldValue(key: string, value: unknown) {
  editor.paramValues = { ...editor.paramValues, [key]: value };
  paramTouched.value = new Set(paramTouched.value).add(key);
}

function onRiskUpdate(value: RiskFormValue) {
  riskForm.value = value;
  riskError.value = null;
}

/* ---------------- 加载 ---------------- */

/** F-23：切换策略/刷新时用序号丢弃旧响应，避免 A 的迟到详情覆盖后选中的 B。 */
let _detailSeq = 0;
let _instancesSeq = 0;

async function load() {
  if (!strategyId.value) return;
  const detailSeq = ++_detailSeq;
  const instancesSeq = ++_instancesSeq;
  loading.value = true;
  error.value = null;
  try {
    const [nextDetail, nextInstances] = await Promise.all([
      strategiesApi.get(strategyId.value),
      strategiesApi.instances(),
    ]);
    if (detailSeq !== _detailSeq) return;
    if (instancesSeq === _instancesSeq) instances.value = nextInstances.instances;
    applyDetail(nextDetail, selectedVersion.value);
  } catch (e) {
    if (detailSeq !== _detailSeq) return;
    error.value = errorText(e);
  } finally {
    if (detailSeq === _detailSeq) loading.value = false;
  }
}

async function refreshInstances() {
  const seq = ++_instancesSeq;
  try {
    const next = await strategiesApi.instances();
    if (seq !== _instancesSeq) return;
    instances.value = next.instances;
  } catch (e) {
    if (seq !== _instancesSeq) return;
    actionError.value = errorText(e);
  }
}

/** 启停后只刷新详情字段，保留未保存的编辑内容。 */
async function refreshDetailOnly() {
  if (!detail.value) return;
  // 详情刷新一经发起即作废在途运行检查（其基于旧详情/草稿），迟到响应不得回填。
  _invalidateDryRun();
  const seq = ++_detailSeq;
  try {
    const next = await strategiesApi.get(detail.value.strategy_id);
    if (seq !== _detailSeq) return;
    detail.value = next;
    if (
      selectedVersion.value !== null &&
      !next.versions.some((item) => item.version === selectedVersion.value)
    ) {
      selectedVersion.value = next.current_version ?? null;
      loadEditor();
    }
  } catch (e) {
    if (seq !== _detailSeq) return;
    actionError.value = errorText(e);
  }
}

/* ---------------- 版本操作（统一内容型确认弹窗） ---------------- */

const confirmOpen = computed({
  get: () => confirmState.value !== null,
  set: (value: boolean) => {
    if (!value) closeConfirm();
  },
});

const confirmTitle = computed(() => confirmState.value?.title ?? "请确认");
const confirmConsequence = computed(() => {
  const kind = confirmState.value?.kind;
  if (kind === "switch") {
    return "切换只影响新建实例与详情默认版本；运行中实例仍沿用已绑版本，不会自动切换。";
  }
  if (kind === "delete-version") {
    return "删除后不可恢复；被实例或回测记录引用的版本会被后端拒绝删除。";
  }
  if (kind === "stop-instance" || kind === "stop-all") {
    // 统一停止语义：只停策略运行，不触碰持仓。
    return "停止只结束策略运行，不会自动平仓；已有持仓请在策略内平仓，或确认保护单后手工处理。";
  }
  // R-22：历史回测不阻塞删除；历史报告保留策略名，实例/进行中回测仍会阻塞。
  return "删除后不可恢复；历史回测记录会保留，并继续显示该策略名称。策略仍有运行实例时请先停止并删除实例；存在进行中的回测时请先等待完成或取消。";
});
function requestSwitchVersion(version: number) {
  if (!detail.value || busy.value) return;
  if (running.value) {
    message.warning("存在运行中实例，请先停止实例再切换版本");
    return;
  }
  confirmError.value = null;
  confirmState.value = {
    kind: "switch",
    title: "切换当前版本",
    version,
    confirmText: "确认切换",
  };
}

function requestDeleteVersion(version: number) {
  if (!detail.value || busy.value) return;
  if (running.value) {
    message.warning("存在运行中实例，请先停止实例再删除版本");
    return;
  }
  confirmError.value = null;
  confirmState.value = {
    kind: "delete-version",
    title: "删除版本",
    version,
    confirmText: "删除版本",
  };
}

function requestDeleteStrategy() {
  if (!detail.value || busy.value) return;
  confirmError.value = null;
  confirmState.value = {
    kind: "delete-strategy",
    title: "删除策略",
    version: null,
    confirmText: "删除策略",
  };
}

function requestStopInstance(inst: StrategyInstance) {
  if (!detail.value || busy.value || busyInstance.value) return;
  if (!isActiveInstanceStatus(inst.status)) {
    void startInstance(inst);
    return;
  }
  confirmError.value = null;
  confirmState.value = {
    kind: "stop-instance",
    title: "停止实例",
    version: null,
    instanceId: inst.instance_id,
    confirmText: "停止实例",
  };
}

function requestStopAll() {
  if (!detail.value || busy.value) return;
  confirmError.value = null;
  confirmState.value = {
    kind: "stop-all",
    title: "停止全部实例",
    version: null,
    instanceId: null,
    confirmText: "停止全部实例",
  };
}

function closeConfirm() {
  if (confirmBusy.value) return;
  confirmState.value = null;
  confirmError.value = null;
}

/* ---------------- 历史版本代码预览（F-25，只读，不改变版本切换语义） ---------------- */

const codePreviewVersion = ref<StrategyVersion | null>(null);
const codePreviewOpen = computed({
  get: () => codePreviewVersion.value !== null,
  set: (value: boolean) => {
    if (!value) codePreviewVersion.value = null;
  },
});

function openCodePreview(version: StrategyVersion) {
  codePreviewVersion.value = version;
}

async function runConfirm() {
  const state = confirmState.value;
  if (!state || confirmBusy.value || !detail.value) return;
  confirmBusy.value = true;
  confirmError.value = null;
  try {
    if (state.kind === "switch" && state.version !== null) {
      busy.value = "switch";
      const next = await strategiesApi.switchVersion(detail.value.strategy_id, state.version);
      applyDetail(next, state.version);
      message.success(`当前版本已切换为 v${state.version}`);
    } else if (state.kind === "delete-version" && state.version !== null) {
      busy.value = "delete";
      await strategiesApi.deleteVersion(detail.value.strategy_id, state.version);
      message.success(`v${state.version} 已删除`);
      await load();
    } else if (state.kind === "delete-strategy") {
      busy.value = "delete-strategy";
      await strategiesApi.deleteStrategy(detail.value.strategy_id);
      message.success("策略已删除");
      confirmState.value = null;
      await router.push("/strategies");
      return;
    } else if (state.kind === "stop-instance" && state.instanceId) {
      busy.value = "stop";
      await strategiesApi.stop(state.instanceId);
      message.success("实例已停止，未自动平仓");
      await Promise.all([refreshInstances(), refreshDetailOnly()]);
    } else if (state.kind === "stop-all") {
      busy.value = "stop";
      const result = await strategiesApi.stopStrategy(detail.value.strategy_id);
      const failed = result.failed ?? [];
      if (failed.length) {
        confirmError.value = `部分实例停止失败：${failed
          .map((item) => `${item.instance_id}（${item.message || item.code}）`)
          .join("；")}`;
        await Promise.all([refreshInstances(), refreshDetailOnly()]);
        // 保留确认弹窗显示失败原因，便于用户重试/逐个停止。
        return;
      }
      message.success("已停止全部实例，未自动平仓");
      await Promise.all([refreshInstances(), refreshDetailOnly()]);
    }
    confirmState.value = null;
  } catch (e) {
    confirmError.value = errorText(e);
  } finally {
    confirmBusy.value = false;
    busy.value = "";
  }
}

/* ---------------- 运行检查 / 保存 ---------------- */

/** 保存与运行检查共用的版本 payload（INV-B2-06/D8）：
 *  params/params_schema/plan/ir/source_code/entrypoints 必须同源，禁止两套构造。
 *  本地校验失败时写 formError/riskError 并返回 null。 */
function buildVersionPayload(): StrategyVersionPayload | null {
  const current = detail.value;
  const version = selected.value;
  if (!current || !version) {
    formError.value = "请先选择要保存/检查的版本";
    return null;
  }
  // 历史版本行可能早于 PLAN 落库；仅当前版本可回退到详情顶层快照。
  const versionPlan =
    version.plan ??
    (version.version === currentVersion.value ? (current.plan ?? null) : null);
  if (!versionPlan) {
    formError.value = "该版本缺少 STRATEGY_PLAN，不能保存新版本；请通过新建向导创建策略";
    return null;
  }
  const versionKind = version.kind ?? "LEGACY";
  formError.value = null;
  riskError.value = null;

  const values = paramFormValues.value;
  // 字段级内联错误（R-03/INV-B2-04）：先标记尝试保存，让所有字段错误可见，再阻断。
  paramSubmitAttempted.value = true;
  const fieldErrors = paramAllErrors.value;
  const firstFieldError = Object.values(fieldErrors)[0] ?? null;
  if (firstFieldError) {
    formError.value = firstFieldError;
    editorTab.value = "params";
    return null;
  }
  const riskMessage = riskEditable.value ? validateRiskForm(riskForm.value) : null;
  if (riskMessage) {
    riskError.value = riskMessage;
    return null;
  }

  const params: Record<string, unknown> = { ...values };
  // 风控随版本保存；关闭维度提交 null（§8.2.2）。运行中只读时不改动版本已有 risk。
  if (riskEditable.value) params.risk = riskPayload(riskForm.value);

  if (versionKind === "IR") {
    const versionIr =
      version.ir ??
      (version.version === currentVersion.value ? (current.ir ?? null) : null);
    if (!versionIr) {
      formError.value = "该 IR 版本缺少 IR 本体，不能保存新版本；请通过新建向导创建策略";
      return null;
    }
    // IR 新版本：PLAN/IR 必须原样携带；不提交 code。params_schema 以后端 IR 规范化为准。
    return {
      mode: "IR",
      plan: versionPlan,
      ir: versionIr,
      params,
      changelog: editor.changelog.trim(),
    };
  }
  if (versionKind === "CODE") {
    // B8-D：入口映射来自版本持久化列，禁止按源码类声明顺序推断；
    // 旧版本未持久化 entrypoints 时只能新建 CODE 版本。
    const entrypoints = version.code_entrypoints ?? current.code_entrypoints;
    const ruleIds = versionPlan.rules.map((rule) => rule.id);
    if (
      !entrypoints ||
      !ruleIds.length ||
      ruleIds.some((id) => !entrypoints[id]) ||
      Object.keys(entrypoints).length !== ruleIds.length
    ) {
      formError.value =
        "该 CODE 版本缺少可用的代码入口映射（code.entrypoints），不能保存新版本；请新建 CODE 版本";
      editorTab.value = "code";
      return null;
    }
    // CODE 新版本：PLAN + source_code + code.entrypoints（不再发旧 code 字符串）。
    return {
      mode: "CODE",
      plan: versionPlan,
      source_code: editor.code,
      entrypoints,
      params_schema: schemaObject.value,
      params,
      changelog: editor.changelog.trim(),
    };
  }
  formError.value = "历史策略只读，不能保存新版本";
  return null;
}

/** 同一版本 payload → dry-run 草稿请求（不落库；sample_profile 固定 default）。 */
function buildDryRunDraft(payload: StrategyVersionPayload): StrategyDryRunDraftInput {
  if (payload.mode === "CODE") {
    return {
      mode: "CODE",
      plan: payload.plan,
      source_code: payload.source_code,
      code: { entrypoints: payload.entrypoints },
      params_schema: payload.params_schema,
      params: payload.params,
      sample_profile: "default",
    };
  }
  return {
    mode: "IR",
    plan: payload.plan,
    ir: payload.ir,
    params: payload.params,
    sample_profile: "default",
  };
}

function _invalidateDryRun() {
  // 递增代次后再 abort：即使底层请求不响应 abort，迟到响应也会因代次不匹配被丢弃。
  _dryRunEpoch += 1;
  _dryRunController?.abort();
  _dryRunController = null;
  if (busy.value === "check") busy.value = "";
}

/** 保存/启动失败时把 dry-run 明细填进运行检查面板，避免只弹一句 API 错误。 */
function showMutationDryRunFailure(error: unknown): void {
  if (!isDryRunFailure(error)) return;
  // 保存/启动门禁失败的面板优先于任何在途运行检查，避免旧响应覆盖本次错误明细。
  _invalidateDryRun();
  const info = dryRunErrorInfo(error);
  dryRunReport.value = info.report;
  dryRunErrorText.value = info.report ? null : info.summary;
  dryRunHint.value = info.hint;
}

/** R-09：运行检查用当前编辑内容（草稿），展示 layers/actions/logs/errors/duration/sample。
 *  请求中按钮禁用防重复；可取消；超时由 `apiFetch` 转中文 Error，不白屏。 */
async function runDryCheck() {
  if (busy.value || legacy.value) return;
  const payload = buildVersionPayload();
  if (!payload) return;
  const epoch = ++_dryRunEpoch;
  const controller = new AbortController();
  _dryRunController = controller;
  busy.value = "check";
  dryRunReport.value = null;
  dryRunErrorText.value = null;
  dryRunHint.value = null;
  try {
    const response = await strategiesApi.dryRun(buildDryRunDraft(payload), {
      signal: controller.signal,
    });
    if (epoch !== _dryRunEpoch) return;
    dryRunReport.value = reportFromResponse(response);
    dryRunHint.value = "运行检查通过；可保存新版本或启动实例。";
  } catch (e) {
    if (epoch !== _dryRunEpoch) return;
    if (e instanceof ApiAbortError) {
      dryRunHint.value = "已取消本次运行检查；未保存或启动任何内容。";
      return;
    }
    const info = dryRunErrorInfo(e);
    dryRunReport.value = info.report;
    dryRunErrorText.value = info.report ? null : info.summary;
    dryRunHint.value = info.hint;
  } finally {
    if (epoch === _dryRunEpoch) {
      if (_dryRunController === controller) _dryRunController = null;
      busy.value = "";
    }
  }
}

/** U-07：取消在途运行检查；只读操作，不影响策略/实例。
 *  主动取消直接写提示，不依赖 catch 的异步回调（abort 后 catch 因代次变化被丢弃）。 */
function cancelDryRunCheck() {
  _invalidateDryRun();
  dryRunReport.value = null;
  dryRunErrorText.value = null;
  dryRunHint.value = "已取消本次运行检查；未保存或启动任何内容。";
}

const dryRunVerdictText = computed(() =>
  dryRunReport.value ? verdictLabel(dryRunReport.value.verdict) : "",
);
const dryRunVerdictType = computed(() =>
  dryRunReport.value ? verdictTagType(dryRunReport.value.verdict) : "warning",
);
const dryRunSampleText = computed(() => sampleText(dryRunReport.value?.sample ?? null));

/** 错误来源定位：layer 单独以标签展示，这里只补充 symbol/rule 等定位信息。 */
function dryRunErrorScope(item: DryRunErrorItem): string {
  return [item.symbol, item.rule_id]
    .filter((value): value is string => Boolean(value))
    .join(" · ");
}

async function saveVersion() {
  if (!detail.value || !selected.value || busy.value) return;
  if (!canModifyVersion.value) {
    message.warning(
      legacy.value ? "历史策略只读，不能保存新版本" : "运行中实例存在，请先停止实例再保存新版本",
    );
    return;
  }
  const payload = buildVersionPayload();
  if (!payload) return;

  busy.value = "save";
  try {
    const next = await strategiesApi.addVersion(detail.value.strategy_id, payload);
    applyDetail(next, next.current_version ?? null);
    message.success("新版本已保存，并设为当前版本");
    // 保存成功即代表该快照已通过后端门禁；清掉旧检查明细，避免对应到过期草稿。
    dryRunReport.value = null;
    dryRunErrorText.value = null;
    dryRunHint.value = null;
  } catch (e) {
    if (e instanceof StrategyApiError && e.code === "RISK_CONFIG_INVALID") {
      riskError.value = riskConfigErrorText(e.code) ?? operationErrorMessage(e, "风控配置不合法");
    } else {
      formError.value = operationErrorMessage(e, "保存失败，请稍后重试。");
      showMutationDryRunFailure(e);
      // 运行检查失败通常指向源码/沙箱；不要一律跳到参数页。
      if (!isDryRunFailure(e)) editorTab.value = "params";
    }
  } finally {
    busy.value = "";
  }
}

/* ---------------- 实例启停 ---------------- */

const busyInstance = ref<string | null>(null);
const hasActiveAccount = computed(() => tradeAccounts.activeId !== null);
const isAdmin = computed(() => auth.user?.role === "admin");

/** 换月联动（设计 §14.4）：实例绑定账号 + 订阅品种命中 active plan 才显示；
 *  实例绑定 retained 账号也按该账号匹配（计划按 account_id 精确索引，不跨账号）。 */
function instanceRollPlan(inst: StrategyInstance): RollPlanView | null {
  const symbols = inst.subscriptions.map((item) => item.symbol);
  return rolls.planForInstance(inst.account_id, symbols);
}

async function startStrategyAll() {
  if (!detail.value || busy.value) return;
  if (legacy.value) {
    message.warning("历史策略需迁移后运行，不能启动");
    return;
  }
  if (!hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  actionError.value = null;
  busy.value = "start";
  try {
    const result = await strategiesApi.startStrategy(detail.value.strategy_id);
    const failed = result.failed ?? [];
    if (failed.length) {
      actionError.value = `部分实例操作失败：${failed
        .map((item) => `${item.instance_id}（${item.message || item.code}）`)
        .join("；")}`;
    } else {
      message.success("已提交启动全部实例");
      dryRunReport.value = null;
      dryRunErrorText.value = null;
      dryRunHint.value = null;
    }
    await Promise.all([refreshInstances(), refreshDetailOnly()]);
  } catch (e) {
    // 启动门禁失败（dry-run fail-closed）由运行检查卡单独展示，避免操作卡重复同一条错误。
    if (isDryRunFailure(e)) {
      showMutationDryRunFailure(e);
    } else {
      actionError.value = operationErrorMessage(e, "启动失败，请稍后重试。");
    }
  } finally {
    busy.value = "";
  }
}

/** 启动立即执行；停止统一走确认弹窗（不自动平仓）。 */
function requestToggleInstance(inst: StrategyInstance) {
  if (isActiveInstanceStatus(inst.status)) {
    requestStopInstance(inst);
    return;
  }
  void startInstance(inst);
}

async function startInstance(inst: StrategyInstance) {
  if (legacy.value) {
    message.warning("历史策略需迁移后运行，不能启动");
    return;
  }
  if (busyInstance.value) {
    // F-24：按钮已禁用；若从其他入口触发，给出明确提示而不是静默 return。
    if (busyInstance.value !== inst.instance_id) {
      message.warning("正在处理其他实例，请稍候");
    }
    return;
  }
  if (!hasActiveAccount.value && !isAdmin.value) {
    message.warning("请先创建并激活交易账号");
    return;
  }
  busyInstance.value = inst.instance_id;
  actionError.value = null;
  try {
    await strategiesApi.start(inst.instance_id);
    message.success("实例已提交启动，绑定当前激活交易账号");
    dryRunReport.value = null;
    dryRunErrorText.value = null;
    dryRunHint.value = null;
    await Promise.all([refreshInstances(), refreshDetailOnly()]);
  } catch (e) {
    // 启动门禁失败（dry-run fail-closed）由运行检查卡单独展示，避免操作卡重复同一条错误。
    if (isDryRunFailure(e)) {
      showMutationDryRunFailure(e);
    } else {
      actionError.value = operationErrorMessage(e, "启动失败，请稍后重试。");
    }
  } finally {
    busyInstance.value = null;
  }
}

/* ---------------- 新建实例 ---------------- */

const instanceOpen = ref(false);
const instanceForm = reactive({
  version: 1,
  capital: "1000000",
});
/** 订阅结构化编辑：品种 + 周期下拉，禁止 symbol@interval 逗号文本。 */
const instanceSubscriptions = ref<SubscriptionDraft[]>([]);

interface SubscriptionDraft {
  symbol: string;
  interval: string;
}

const versionOptions = computed(() =>
  versions.value.map((item) => ({
    label: `v${item.version}${item.changelog ? ` · ${item.changelog}` : ""}`,
    value: item.version,
  })),
);

/** 实例所选版本的 PLAN（旧版本缺少版本快照时回退详情顶层）。 */
const instanceVersion = computed(
  () => versions.value.find((item) => item.version === instanceForm.version) ?? selected.value,
);
const instancePlan = computed(() => {
  const version = instanceVersion.value;
  const fallback =
    version && version.version === currentVersion.value ? (detail.value?.plan ?? null) : null;
  return version?.plan ?? fallback ?? detail.value?.plan ?? null;
});
const instanceSymbols = computed(() => {
  const symbols = instancePlan.value?.universe?.symbols ?? detail.value?.universe ?? [];
  return [...new Set(symbols.filter(Boolean))];
});
const instanceSymbolOptions = computed(() =>
  instanceSymbols.value.map((symbol) => ({ label: symbol, value: symbol })),
);
const instanceIntervals = computed(() => {
  const evaluation = instancePlan.value?.timeframes?.evaluation ?? [];
  const values = evaluation.filter(Boolean);
  return values.length ? [...new Set(values)] : ["15m"];
});
const instanceIntervalOptions = computed(() =>
  instanceIntervals.value.map((value) => ({
    label: TIMEFRAME_LABEL[value as keyof typeof TIMEFRAME_LABEL] ?? value,
    value,
  })),
);

/**
 * 按 PLAN universe × 评估周期预填订阅。
 *
 * 多周期规则需要每个品种都收到全部评估周期 bar；只填一个 `rb@15m` 会让
 * 其余品种/周期在运行时缺数据。用户仍可在下方增删行。
 */
function prefillSubscriptions() {
  const symbols = instanceSymbols.value.length ? instanceSymbols.value : ["rb"];
  const intervals = instanceIntervals.value.length ? instanceIntervals.value : ["15m"];
  const rows: SubscriptionDraft[] = [];
  for (const symbol of symbols) {
    for (const interval of intervals) rows.push({ symbol, interval });
  }
  instanceSubscriptions.value = rows;
}

function addSubscription() {
  instanceSubscriptions.value = [
    ...instanceSubscriptions.value,
    {
      symbol: instanceSymbols.value[0] ?? "rb",
      interval: instanceIntervals.value[0] ?? "15m",
    },
  ];
}

function removeSubscription(index: number) {
  if (instanceSubscriptions.value.length <= 1) return;
  instanceSubscriptions.value = instanceSubscriptions.value.filter((_, idx) => idx !== index);
}

function updateSubscription(index: number, patch: Partial<SubscriptionDraft>) {
  instanceSubscriptions.value = instanceSubscriptions.value.map((row, idx) =>
    idx === index ? { ...row, ...patch } : row,
  );
}

function onInstanceVersionChange(value: string | number | null) {
  if (typeof value !== "number") return;
  instanceForm.version = value;
  prefillSubscriptions();
}

function openInstance() {
  if (!detail.value) return;
  if (legacy.value) {
    message.warning("历史策略需迁移后运行，不能创建实例");
    return;
  }
  // C12/§8.1.7：新建实例默认绑定 current_version；用户仍可在弹窗内改选其他版本。
  instanceForm.version =
    currentVersion.value ?? versions.value[versions.value.length - 1]?.version ?? 1;
  instanceForm.capital = "1000000";
  prefillSubscriptions();
  instanceError.value = null;
  instanceOpen.value = true;
}

const instanceBusy = ref(false);

function validateSubscriptions(): string | null {
  if (!instanceSubscriptions.value.length) return "至少需要一个订阅";
  const seen = new Set<string>();
  for (const row of instanceSubscriptions.value) {
    if (!row.symbol || !row.interval) return "订阅品种和周期都不能为空";
    const key = `${row.symbol}@${row.interval}`;
    if (seen.has(key)) return `订阅 ${key} 重复`;
    seen.add(key);
  }
  return null;
}

async function submitInstance() {
  if (!detail.value || instanceBusy.value) return;
  instanceError.value = null;
  const subError = validateSubscriptions();
  if (subError) {
    instanceError.value = subError;
    return;
  }
  instanceBusy.value = true;
  try {
    const capital = Number(instanceForm.capital);
    if (!Number.isFinite(capital) || capital <= 0) throw new Error("资金切片必须为正数");
    await strategiesApi.createInstance(detail.value.strategy_id, {
      version: instanceForm.version,
      subscriptions: instanceSubscriptions.value.map((row) => ({
        symbol: row.symbol,
        interval: row.interval,
      })),
      capital_slice: String(capital),
    });
    instanceOpen.value = false;
    editorTab.value = "monitor";
    message.success("实例已创建，当前为已停止状态；启动后绑定当前激活交易账号");
    await Promise.all([refreshInstances(), refreshDetailOnly()]);
  } catch (e) {
    instanceError.value = errorText(e);
  } finally {
    instanceBusy.value = false;
  }
}

/* ---------------- 日志 ---------------- */

const logsOpen = ref(false);
const logsInstance = ref<StrategyInstance | null>(null);
const logs = ref<StrategyLogItem[]>([]);
const logsLoading = ref(false);
/** 日志请求可取消（U-07）：关闭弹窗/重试/组件卸载时放弃在途请求。 */
let _logsController: AbortController | null = null;

function onInstanceModalClosed() {
  instanceError.value = null;
}

function _cancelLogs() {
  _logsController?.abort();
  _logsController = null;
}

async function loadLogs(inst: StrategyInstance) {
  _cancelLogs();
  const controller = new AbortController();
  _logsController = controller;
  logsLoading.value = true;
  logsError.value = null;
  try {
    logs.value = (await strategiesApi.logs(inst.instance_id, 200, controller.signal)).logs;
  } catch (e) {
    if (e instanceof ApiAbortError) return;
    logs.value = [];
    logsError.value = errorText(e);
  } finally {
    if (_logsController === controller) {
      _logsController = null;
      logsLoading.value = false;
    }
  }
}

/** U-07：取消在途日志加载；只读请求，不影响策略实例运行。 */
function cancelLogs() {
  _cancelLogs();
  logsLoading.value = false;
}

async function openLogs(inst: StrategyInstance) {
  logsInstance.value = inst;
  logsOpen.value = true;
  logs.value = [];
  logsError.value = null;
  await loadLogs(inst);
}

function retryLogs() {
  if (logsInstance.value) void loadLogs(logsInstance.value);
}

function onLogsModalClosed() {
  // 关闭弹窗即放弃在途日志请求，避免离开后继续等待长请求。
  cancelLogs();
  logsError.value = null;
}

/* ---------------- 展示辅助 ---------------- */

function fmtTime(value: string | null | undefined): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

/** 归属展示：不显示数字 ID；本人显示“我的策略”，admin 看他人显示 username。 */
const ownerText = computed(() => {
  const item = detail.value;
  if (!item) return "";
  const selfId = auth.user?.id ?? null;
  if (item.owner_id !== null && item.owner_id !== undefined && item.owner_id === selfId) {
    return "我的策略";
  }
  if (item.owner_username) return item.owner_username;
  if (item.owner_id === null || item.owner_id === undefined) {
    return isAdmin.value ? "" : "我的策略";
  }
  return "其他用户";
});

const ownerConfirmText = computed(() => ownerText.value || "未知归属");

function statusType(status: string): "default" | "success" | "warning" | "error" | "info" {
  if (status === "RUNNING") return "success";
  if (status === "STARTING" || status === "RECOVERING") return "warning";
  if (status === "FAILED" || status === "ERROR") return "error";
  if (status === "STOPPED") return "default";
  return "info";
}

function runTagType(state: StrategyRunState): "success" | "warning" | "default" {
  if (state === "running") return "success";
  if (state === "mixed") return "warning";
  return "default";
}

function subscriptionsText(inst: StrategyInstance): string {
  return (inst.subscriptions ?? []).map((item) => `${item.symbol}@${item.interval}`).join(" / ");
}

/** 实例启动时冻结的 R-10 上限（只读）。 */
function frozenRiskText(inst: StrategyInstance): string {
  const raw = inst.risk_limits;
  if (!raw) return "风控未冻结";
  const fmt = (value: unknown): string => {
    if (value === null) return "关闭";
    const number = Number(value);
    return Number.isFinite(number) ? `${Math.round(number * 10000) / 100}%` : "—";
  };
  return `风控 ${fmt(raw.max_symbol_margin_pct)} / ${fmt(raw.max_total_margin_pct)}`;
}

function binding(inst: StrategyInstance) {
  return boundAccountDisplay(inst, tradeAccounts.accounts);
}

function onAccountChanged() {
  void refreshInstances();
  void tradeAccounts.load();
}

onMounted(async () => {
  rolls.ensure();
  window.addEventListener("trade-account-changed", onAccountChanged);
  if (!tradeAccounts.loaded) await tradeAccounts.load();
  await load();
  if (editorTab.value === "backtest") void loadBacktestRuns();
});

onUnmounted(() => {
  window.removeEventListener("trade-account-changed", onAccountChanged);
  _cancelLogs();
  _invalidateDryRun();
});

watch(strategyId, () => {
  // 切换策略立即作废旧请求并清空旧详情，避免 A 的详情在 B 页面继续显示。
  _detailSeq += 1;
  _instancesSeq += 1;
  _invalidateDryRun();
  selectedVersion.value = null;
  detail.value = null;
  instances.value = [];
  codePreviewVersion.value = null;
  error.value = null;
  formError.value = null;
  actionError.value = null;
  dryRunReport.value = null;
  dryRunErrorText.value = null;
  dryRunHint.value = null;
  void load();
});
</script>

<template>
  <div class="strategy-detail">
    <div class="page-head">
      <div class="head-left">
        <n-button size="small" quaternary data-testid="back-to-strategies" @click="router.push('/strategies')">
          ← 策略库
        </n-button>
        <div>
          <div class="page-title">{{ detail?.name ?? strategyId }}</div>
          <div class="page-sub num">
            <n-tag size="tiny" :bordered="false" :type="legacy ? 'default' : 'info'" data-testid="strategy-kind">
              {{ kindLabel }}
            </n-tag>
            {{ detail?.strategy_id ?? strategyId }} · {{ summaryText }}
            <template v-if="ownerText"> · 归属：{{ ownerText }}</template>
            <template v-if="detail?.updated_at"> · 更新于 {{ fmtTime(detail.updated_at) }}</template>
            <template v-if="detail?.plan_source"> · {{ planSource }}</template>
          </div>
        </div>
      </div>
      <n-space align="center" :size="8">
        <n-tag :bordered="false" :type="runTagType(summary.status)" data-testid="strategy-run-state">
          {{ runStateLabel(summary.status) }} · {{ summary.running }}/{{ summary.total }}
        </n-tag>
        <n-button size="small" :loading="loading" @click="load">刷新</n-button>
      </n-space>
    </div>

    <n-alert v-if="error" type="error" closable class="page-alert" @close="error = null">
      <div class="alert-row">
        <span>{{ error }}</span>
        <n-button size="tiny" tertiary data-testid="detail-error-retry" @click="load">重试</n-button>
      </div>
    </n-alert>
    <n-alert
      v-if="legacy"
      type="warning"
      :bordered="false"
      class="page-alert"
      data-testid="strategy-legacy-banner"
    >
      历史策略，需迁移后运行：只读展示历史报告；不能创建实例、启动或重跑回测。
    </n-alert>

    <n-spin :show="loading">
      <div v-if="!detail && !loading" class="empty-block">
        <n-empty description="策略不存在或无权访问" />
      </div>

      <div v-else-if="detail" class="detail-layout">
        <!-- 左：历史版本 -->
        <n-card class="versions-card" title="历史版本">
          <div class="version-list">
            <div
              v-for="version in [...versions].reverse()"
              :key="version.version"
              class="version-row"
              :class="{ active: version.version === selectedVersion }"
              data-testid="version-row"
              @click="selectVersion(version.version)"
            >
              <div class="version-head">
                <span class="version-tag num">v{{ version.version }}</span>
                <n-tag v-if="version.version === currentVersion" size="tiny" type="success" :bordered="false">
                  当前
                </n-tag>
                <n-tag v-if="version.version === selectedVersion" size="tiny" :bordered="false">查看中</n-tag>
                <n-tag size="tiny" :bordered="false" type="default">{{ version.kind ?? "LEGACY" }}</n-tag>
                <n-button
                  size="tiny"
                  text
                  type="primary"
                  class="version-code-btn"
                  data-testid="version-code-preview"
                  @click.stop="openCodePreview(version)"
                >
                  代码
                </n-button>
              </div>
              <div class="version-log">{{ version.changelog || "无说明" }}</div>
              <div class="version-meta num">{{ fmtTime(version.created_at) }}</div>
              <div v-if="version.version !== currentVersion" class="version-actions">
                <n-button
                  size="tiny"
                  :disabled="running || busy !== ''"
                  @click.stop="requestSwitchVersion(version.version)"
                >
                  设为当前
                </n-button>
                <n-button
                  size="tiny"
                  type="error"
                  tertiary
                  :disabled="running || busy !== ''"
                  @click.stop="requestDeleteVersion(version.version)"
                >
                  删除
                </n-button>
              </div>
            </div>
            <n-empty v-if="versions.length === 0" description="暂无版本" />
          </div>
          <n-alert v-if="running" type="info" :bordered="false" class="version-hint">
            运行中实例存在：禁止切换/删除版本，请先停止实例。
          </n-alert>
        </n-card>

        <!-- 中：代码 / 参数 / 实例 -->
        <n-card class="editor-card">
          <div class="editor-head">
            <div>
              <span class="editor-title">v{{ selected?.version ?? "-" }}</span>
              <span v-if="selected?.version === currentVersion" class="editor-sub">当前版本</span>
              <span v-else class="editor-sub">历史版本（保存将创建新版本）</span>
            </div>
            <span class="editor-meta num">{{ selected?.code_hash?.slice(0, 12) ?? "-" }}</span>
          </div>

          <n-alert v-if="legacy" type="warning" :bordered="false" class="editor-alert">
            历史策略（LEGACY）只读：规则、参数与源码仅展示，不提供“用旧运行时试跑”入口。
          </n-alert>
          <n-alert v-else-if="running" type="info" :bordered="false" class="editor-alert">
            该策略存在运行中实例：代码、参数与风控只读；停止实例后可编辑并保存新版本。
          </n-alert>
          <n-alert v-else-if="kind === 'IR'" type="info" :bordered="false" class="editor-alert">
            IR 规则/条件/状态机只读；可调整参数后保存新版本（PLAN/IR 随版本冻结）。
          </n-alert>
          <n-alert v-else-if="kind === 'CODE'" type="info" :bordered="false" class="editor-alert">
            可编辑源码与参数并保存新版本；PLAN 元数据随版本冻结，源码入口类与 PLAN 规则按顺序一一对应。
          </n-alert>
          <n-alert v-else-if="!canModifyVersion" type="info" :bordered="false" class="editor-alert">
            该版本为只读快照。
          </n-alert>
          <n-alert v-if="formError" type="error" closable :bordered="false" class="editor-alert" @close="formError = null">
            {{ formError }}
          </n-alert>

          <n-tabs v-model:value="editorTab" type="line" @update:value="onEditorTab">
            <n-tab-pane name="rules" tab="规则">
              <div class="rules-tab" data-testid="strategy-rules">
                <n-alert
                  v-if="ruleCards.length === 0"
                  type="info"
                  :bordered="false"
                  data-testid="strategy-rules-empty"
                >
                  该版本未声明 STRATEGY_PLAN 规则（历史版本只读）。新版本必须同时提供 PLAN 与 IR/CODE。
                </n-alert>

                <div v-if="ruleChain.length" class="rule-chain">
                  <div class="chain-label">执行链路（只读）</div>
                  <div class="chain-line">{{ ruleChain.join(" → ") }}</div>
                </div>

                <div v-for="card in ruleCards" :key="card.id" class="rule-card" :data-testid="`rule-card-${card.id}`">
                  <div class="rule-card-head">
                    <span class="rule-name">{{ card.name }}</span>
                    <n-tag size="tiny" :bordered="false" :type="card.enabled ? 'success' : 'default'">
                      {{ card.enabled ? "启用" : "停用" }}
                    </n-tag>
                    <span class="rule-id num">{{ card.id }}</span>
                    <span class="rule-exec num">
                      {{ card.evaluate_on?.join(" / ") || "—" }} 评估 →
                      {{ card.execution.timeframe || "—" }} 下一根开盘
                    </span>
                  </div>
                  <div class="rule-summary">{{ card.summary || "—" }}</div>
                  <div class="rule-meta num">
                    <span>周期 {{ card.timeframes?.join(" / ") || "—" }}</span>
                    <span>动作 {{ actionLabels(card.actions, irRuleOf(card.id)) }}</span>
                    <span v-if="card.state_count !== null && card.state_count !== undefined">状态 {{ card.state_count }}</span>
                    <span>执行 {{ card.execution.mode }}</span>
                  </div>

                  <template v-if="kind === 'IR' && irRuleOf(card.id)">
                    <div class="rule-block">
                      <div class="block-label">触发条件</div>
                      <div class="block-text">{{ irConditions(irRuleOf(card.id)) }}</div>
                    </div>
                    <div class="rule-block">
                      <div class="block-label">动作</div>
                      <div class="block-text">
                        <span
                          v-for="(action, index) in irActions(irRuleOf(card.id))"
                          :key="index"
                          class="action-chip"
                        >
                          {{ action.text }}
                        </span>
                        <span v-if="irActions(irRuleOf(card.id)).length === 0">—</span>
                      </div>
                    </div>
                    <div v-if="irStateTransitions(irRuleOf(card.id)).length" class="rule-block">
                      <div class="block-label">状态 × 转移（表格，无画布）</div>
                      <div class="state-table">
                        <div class="state-row state-head">
                          <span>状态</span><span>转移</span><span>条件</span><span>动作</span>
                        </div>
                        <div
                          v-for="(transition, index) in irStateTransitions(irRuleOf(card.id))"
                          :key="index"
                          class="state-row"
                        >
                          <span class="num">{{ transition.state }}</span>
                          <span class="num">{{ transition.to }}</span>
                          <span>{{ transition.when }}</span>
                          <span>{{ transition.actions.map((item) => item.text).join(" / ") || "—" }}</span>
                        </div>
                      </div>
                    </div>
                    <div class="rule-meta num">
                      <span>评估周期 {{ irEvaluateOn(irRuleOf(card.id)) }}</span>
                      <span>引用周期 {{ irTimeframes(irRuleOf(card.id)) }}</span>
                      <span>执行 {{ irExecution(irRuleOf(card.id)) }}</span>
                      <span>冷却 {{ irCooldown(irRuleOf(card.id)) }}</span>
                    </div>
                  </template>

                  <div v-else-if="kind === 'CODE'" class="rule-block">
                    <div class="block-label">自定义代码</div>
                    <div class="block-text">
                      阶段/原因由代码声明，本页不展示条件/状态机；未声明时监控页显示“未声明”，不伪造。
                    </div>
                  </div>
                </div>

                <div v-if="detail?.plan" class="plan-meta num">
                  <span>PLAN v{{ detail.plan_schema_version ?? "—" }}</span>
                  <span>hash {{ detail.plan_hash?.slice(0, 12) ?? "—" }}</span>
                  <span>{{ planSource }}</span>
                  <span v-if="detail.compiled_hash">compiled {{ detail.compiled_hash.slice(0, 12) }}</span>
                </div>
              </div>
            </n-tab-pane>

            <n-tab-pane name="params" tab="参数">
              <n-form label-placement="top" size="small">
                <n-empty v-if="paramFields.length === 0" description="该版本未声明可表单化参数" />
                <strategy-param-form
                  v-else
                  :fields="paramFields"
                  :values="paramFormValues"
                  :errors="paramVisibleErrors"
                  :readonly="!canModifyVersion"
                  @change="setFieldValue"
                />
              </n-form>
              <div class="params-foot">
                <span>参数由版本 schema 驱动；保存新版本时随版本冻结。</span>
                <n-button v-if="kind !== 'IR'" size="tiny" tertiary @click="editorTab = 'code'">
                  查看源码 / 参数定义
                </n-button>
              </div>
            </n-tab-pane>

            <n-tab-pane name="code" tab="源码">
              <div class="code-head">
                <span class="section-label">单文件策略代码</span>
                <span class="section-hint">运行检查在隔离沙箱执行样例模拟；保存/启动前强制通过</span>
              </div>
              <code-editor
                v-model="editor.code"
                :readonly="!canModifyVersion"
                height="420px"
                test-id="strategy-code"
              />
              <div class="schema-list">
                <div class="schema-list-title">参数定义（随版本冻结，无 JSON 文本域）</div>
                <n-empty v-if="paramFields.length === 0" description="该版本未声明参数" />
                <div v-for="field in paramFields" :key="field.key" class="schema-row">
                  <span class="schema-label">{{ field.label }}</span>
                  <span class="schema-type num">{{ field.type }}</span>
                  <span v-if="field.description" class="schema-desc">{{ field.description }}</span>
                </div>
                <div class="section-hint">新增/修改参数定义请通过新建策略向导；当前版本编辑只保留已冻结 schema。</div>
              </div>
            </n-tab-pane>

            <n-tab-pane name="monitor" tab="实例监控">
              <div class="instance-head">
                <span class="section-label">共 {{ strategyInstances.length }} 个实例</span>
                <span class="section-hint">启停与日志见右栏/实例行</span>
              </div>
              <n-empty v-if="strategyInstances.length === 0" description="还没有运行实例" />
              <div
                v-for="inst in strategyInstances"
                :key="inst.instance_id"
                class="instance-row"
              >
                <div class="instance-main">
                  <div class="instance-title">
                    <span class="num">{{ inst.instance_id }}</span>
                    <n-tag size="small" :bordered="false" :type="statusType(inst.status)">{{ strategyInstanceStatusLabel(inst.status) }}</n-tag>
                    <RollPlanTag
                      v-if="instanceRollPlan(inst)"
                      kind="ROLLING"
                      label="ROLLING"
                      :plan-id="instanceRollPlan(inst)!.plan_id"
                      test-id="instance-rolling-tag"
                    />
                    <router-link
                      v-if="instanceRollPlan(inst)"
                      :to="rollsPath(instanceRollPlan(inst)!.plan_id)"
                      class="instance-roll-link"
                      data-testid="instance-roll-link"
                    >
                      最近移仓计划
                    </router-link>
                    <n-tag
                      v-if="binding(inst).environment"
                      size="small"
                      :bordered="false"
                      :type="binding(inst).tagType"
                      data-testid="instance-env-tag"
                    >
                      {{ binding(inst).environmentLabel }}
                    </n-tag>
                    <span
                      class="instance-binding"
                      :class="{ 'instance-binding-empty': !binding(inst).bound }"
                      data-testid="instance-binding"
                    >
                      {{ binding(inst).bound ? `绑定 ${binding(inst).label}` : "未绑定账号" }}
                    </span>
                  </div>
                  <div class="instance-meta">
                    <span>v{{ inst.param_version }}</span>
                    <span>{{ subscriptionsText(inst) }}</span>
                    <span class="num">资金 {{ inst.capital_slice }}</span>
                    <span class="num">{{ frozenRiskText(inst) }}</span>
                    <span>最近 bar {{ fmtTime(inst.last_bar_ts) }}</span>
                  </div>
                  <div v-if="inst.last_error" class="instance-error">{{ humanizePendingText(inst.last_error) }}</div>
                </div>
                <n-space>
                  <n-button size="tiny" @click="openLogs(inst)">日志</n-button>
                  <n-button
                    size="tiny"
                    :type="isActiveInstanceStatus(inst.status) ? 'error' : 'primary'"
                    :loading="busyInstance === inst.instance_id"
                    :disabled="
                      busyInstance !== null ||
                      busy !== '' ||
                      (legacy && !isActiveInstanceStatus(inst.status))
                    "
                    :title="
                      legacy && !isActiveInstanceStatus(inst.status)
                        ? '历史策略需迁移后运行'
                        : busyInstance !== null || busy !== ''
                          ? '正在处理其他操作，请稍候'
                          : undefined
                    "
                    @click="requestToggleInstance(inst)"
                  >
                    {{ isActiveInstanceStatus(inst.status) ? "停止" : "启动" }}
                  </n-button>
                </n-space>
              </div>
              <n-divider />
              <instance-state-panel
                :strategy-id="detail.strategy_id"
                :instances="strategyInstances"
                :accounts="tradeAccounts.accounts"
                :execution-text="executionText"
                @start="startInstance"
                @stop="requestStopInstance"
                @logs="openLogs"
              />
            </n-tab-pane>

            <n-tab-pane name="backtest" tab="回测">
              <div class="backtest-head">
                <span class="section-label">该策略历史回测</span>
                <n-button size="tiny" :loading="backtestLoading" @click="loadBacktestRuns">刷新</n-button>
              </div>
              <n-alert v-if="backtestError" type="error" :bordered="false" class="page-alert">
                <div class="alert-row">
                  <span>{{ backtestError }}</span>
                  <n-button size="tiny" tertiary @click="loadBacktestRuns">重试</n-button>
                </div>
              </n-alert>
              <n-spin :show="backtestLoading">
                <n-empty
                  v-if="backtestRuns.length === 0 && !backtestLoading"
                  description="该策略还没有回测记录"
                  data-testid="strategy-backtests-empty"
                />
                <div
                  v-for="item in backtestRuns"
                  :key="item.run_id"
                  class="backtest-row"
                  role="button"
                  tabindex="0"
                  @click="openBacktest(item.run_id)"
                  @keydown.enter="openBacktest(item.run_id)"
                >
                  <span class="backtest-name">{{ item.strategy_name || item.run_id }}</span>
                  <n-tag size="small" :bordered="false">{{ backtestStatusLabel(item.status) }}</n-tag>
                  <span class="num muted">{{ item.progress }}%</span>
                  <span class="num muted">v{{ item.param_version }}</span>
                  <span class="num muted">{{ backtestTime(item.created_at) }}</span>
                </div>
              </n-spin>
            </n-tab-pane>
          </n-tabs>
        </n-card>

        <!-- 右：操作 + R-10 风控 -->
        <div class="side-column">
          <n-card class="actions-card" title="操作">
            <div class="action-meta">
              <span>当前版本 <b class="num">v{{ currentVersion ?? "-" }}</b></span>
              <span>实例 <b class="num">{{ summary.running }}/{{ summary.total }}</b></span>
            </div>

            <n-space vertical :size="8">
              <n-button
                block
                secondary
                :loading="busy === 'check'"
                :disabled="busy !== '' || legacy"
                @click="runDryCheck"
              >
                运行检查
              </n-button>
              <n-button
                v-if="busy === 'check'"
                block
                size="tiny"
                tertiary
                data-testid="run-check-cancel"
                @click="cancelDryRunCheck"
              >
                取消检查
              </n-button>
              <n-button
                block
                secondary
                data-testid="save-version"
                :loading="busy === 'save'"
                :disabled="!canModifyVersion || busy !== ''"
                @click="saveVersion"
              >
                保存新版本
              </n-button>
              <template v-if="strategyInstances.length > 0">
                <n-button
                  v-if="summary.status !== 'running'"
                  block
                  type="primary"
                  data-testid="start-all"
                  :loading="busy === 'start'"
                  :disabled="busy !== '' || legacy"
                  :title="legacy ? '历史策略需迁移后运行' : undefined"
                  @click="startStrategyAll"
                >
                  启动全部实例
                </n-button>
                <n-button
                  v-if="summary.status !== 'stopped'"
                  block
                  type="error"
                  data-testid="stop-all"
                  :loading="busy === 'stop'"
                  :disabled="busy !== ''"
                  @click="requestStopAll"
                >
                  停止全部实例
                </n-button>
              </template>
              <n-alert v-else type="info" :bordered="false">
                该策略没有实例，请先新建实例再启动。
              </n-alert>
              <n-button
                block
                secondary
                :disabled="busy !== '' || legacy"
                :title="legacy ? '历史策略需迁移后运行' : undefined"
                @click="openInstance"
              >
                新建实例
              </n-button>
            </n-space>

            <n-divider />
            <n-button
              block
              type="error"
              tertiary
              :loading="busy === 'delete-strategy'"
              :disabled="busy !== ''"
              @click="requestDeleteStrategy"
            >
              删除策略
            </n-button>

            <n-alert
              v-if="actionError"
              type="error"
              closable
              :bordered="false"
              class="action-alert"
              data-testid="action-error"
              @close="actionError = null"
            >
              {{ actionError }}
            </n-alert>
          </n-card>

          <n-card class="run-check-card" title="运行检查">
            <div class="run-check-body" data-testid="run-check-panel">
              <div
                v-if="busy === 'check'"
                class="run-check-running"
                data-testid="run-check-running"
              >
                <n-spin size="small" />
                <span>正在执行分层检查（静态 → 沙箱 → 样例模拟）…</span>
              </div>

              <template v-else-if="dryRunReport">
                <div class="run-check-summary">
                  <n-tag
                    size="small"
                    :bordered="false"
                    :type="dryRunVerdictType"
                    data-testid="run-check-verdict"
                  >
                    {{ dryRunVerdictText }}
                  </n-tag>
                  <span v-if="dryRunReport.durationMs !== null" class="run-check-meta num">
                    耗时 {{ dryRunReport.durationMs }} ms
                  </span>
                  <n-tag
                    v-if="dryRunReport.sample?.simulated"
                    size="tiny"
                    :bordered="false"
                    type="info"
                  >
                    样例模拟
                  </n-tag>
                </div>

                <div class="run-check-layers" data-testid="run-check-layers">
                  <div
                    v-for="layer in dryRunReport.layers"
                    :key="layer.name"
                    class="run-check-layer"
                    :data-testid="`run-check-layer-${layer.name}`"
                  >
                    <span
                      class="layer-dot"
                      :class="!layer.applicable ? 'layer-na' : layer.ok ? 'layer-ok' : 'layer-fail'"
                    ></span>
                    <span class="layer-name">{{ layerLabel(layer.name) }}</span>
                    <span class="layer-state" :data-applicable="layer.applicable ? 'true' : 'false'">
                      {{ layerStateText(layer) }}
                      <template v-if="layer.applicable && layer.durationMs !== null">
                        · {{ layer.durationMs }} ms
                      </template>
                    </span>
                  </div>
                </div>

                <div v-if="dryRunSampleText" class="run-check-sample" data-testid="run-check-sample">
                  {{ dryRunSampleText }}
                </div>

                <n-alert
                  v-if="dryRunReport.errors.length"
                  type="error"
                  :bordered="false"
                  class="run-check-error-alert"
                  data-testid="run-check-errors"
                >
                  <div class="run-check-error-title">请先修正以下问题</div>
                  <ul class="run-check-error-list">
                    <li
                      v-for="(item, index) in dryRunReport.errors"
                      :key="`${item.layer}-${index}`"
                      class="run-check-error-item"
                      data-testid="run-check-error-item"
                    >
                      <span v-if="item.layer" class="run-check-error-layer">
                        {{ layerLabel(item.layer) }}
                      </span>
                      <span class="run-check-error-msg">{{ item.message }}</span>
                      <span v-if="dryRunErrorScope(item)" class="run-check-error-scope num">
                        {{ dryRunErrorScope(item) }}
                      </span>
                    </li>
                  </ul>
                  <div class="run-check-error-next" data-testid="run-check-error-next">
                    {{ dryRunErrorsNextStep(dryRunReport.errors) }}
                  </div>
                </n-alert>

                <div
                  v-if="dryRunReport.actions.length"
                  class="run-check-section"
                  data-testid="run-check-actions"
                >
                  <div class="run-check-section-label">动作（模拟，不产生真实委托）</div>
                  <div
                    v-for="(action, index) in dryRunReport.actions"
                    :key="action.intent_key || index"
                    class="run-check-action"
                  >
                    <span class="num">{{ action.symbol }}</span>
                    <span class="run-check-action-text">
                      {{ actionLabel(action) }} · {{ action.quantity }} 手
                    </span>
                    <n-tag
                      size="tiny"
                      :bordered="false"
                      :type="action.status === 'EXECUTED' ? 'success' : action.status === 'REJECTED' ? 'error' : 'default'"
                    >
                      {{ actionStatusLabel(action.status) }}
                    </n-tag>
                  </div>
                </div>

                <details v-if="dryRunReport.logs.length" class="run-check-logs" data-testid="run-check-logs">
                  <summary>日志（{{ dryRunReport.logs.length }}）</summary>
                  <div v-for="(log, index) in dryRunReport.logs" :key="index" class="run-check-log">
                    <span class="run-check-log-level num">{{ log.level }}</span>
                    <span class="run-check-log-msg">{{ log.message }}</span>
                  </div>
                </details>
              </template>

              <n-alert
                v-else-if="dryRunErrorText"
                type="error"
                :bordered="false"
                class="run-check-error-alert"
                data-testid="run-check-error"
              >
                {{ dryRunErrorText }}
              </n-alert>

              <div v-else class="run-check-empty" data-testid="run-check-empty">
                尚未运行检查。保存新版本与启动实例前会强制执行；失败将阻断操作。
              </div>

              <div v-if="dryRunHint" class="run-check-hint" data-testid="run-check-hint">
                {{ dryRunHint }}
              </div>
            </div>
          </n-card>

          <n-card class="risk-card">
            <RiskLimitForm
              :form="riskForm"
              :editable="riskEditable && canModifyVersion"
              :source="selected?.version === currentVersion ? (detail.risk_source ?? null) : null"
              :error="riskError"
              @update:form="onRiskUpdate"
            />
          </n-card>
        </div>
      </div>
    </n-spin>

    <n-modal
      v-model:show="instanceOpen"
      preset="card"
      title="新建运行实例"
      :style="{ width: 'var(--modal-w-md)', maxWidth: 'var(--modal-viewport-cap)' }"
      :mask-closable="!instanceBusy"
      :close-on-esc="!instanceBusy"
      :closable="!instanceBusy"
      @after-leave="onInstanceModalClosed"
    >
      <n-form label-placement="top" size="small">
        <n-form-item label="策略版本">
          <n-select
            :value="instanceForm.version"
            :options="versionOptions"
            :disabled="instanceBusy"
            @update:value="onInstanceVersionChange"
          />
        </n-form-item>
        <n-form-item label="订阅（品种 + 周期，来自 PLAN）">
          <div class="subscription-block">
            <div
              v-for="(row, index) in instanceSubscriptions"
              :key="`${index}-${row.symbol}-${row.interval}`"
              class="subscription-row"
              :data-testid="`instance-subscription-${index}`"
            >
              <n-select
                :value="row.symbol || null"
                :options="instanceSymbolOptions"
                size="small"
                placeholder="品种"
                :disabled="instanceBusy"
                class="sub-symbol"
                @update:value="(value: string) => updateSubscription(index, { symbol: value })"
              />
              <n-select
                :value="row.interval || null"
                :options="instanceIntervalOptions"
                size="small"
                placeholder="周期"
                :disabled="instanceBusy"
                class="sub-interval"
                @update:value="(value: string) => updateSubscription(index, { interval: value })"
              />
              <n-button
                size="tiny"
                text
                type="error"
                :disabled="instanceBusy || instanceSubscriptions.length <= 1"
                @click="removeSubscription(index)"
              >
                移除
              </n-button>
            </div>
            <div class="subscription-actions">
              <n-button size="tiny" tertiary :disabled="instanceBusy" @click="addSubscription">
                添加订阅
              </n-button>
              <span class="section-hint">
                默认按 PLAN 品种 × 评估周期预填；不需要的组合可移除。
              </span>
            </div>
          </div>
        </n-form-item>
        <n-form-item label="资金切片">
          <n-input v-model:value="instanceForm.capital" :disabled="instanceBusy" placeholder="1000000" />
        </n-form-item>
        <n-alert type="info" :bordered="false" data-testid="instance-binding-hint">
          创建后默认为已停止状态，不校验交易账号；启动时自动绑定当前激活交易账号，由账号环境决定仿真/实盘。
        </n-alert>
        <n-alert
          v-if="instanceError"
          type="error"
          :bordered="false"
          class="form-alert"
          data-testid="instance-create-error"
        >
          {{ instanceError }}
        </n-alert>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" :disabled="instanceBusy" @click="instanceOpen = false">取消</n-button>
          <n-button
            size="small"
            type="primary"
            :loading="instanceBusy"
            :disabled="instanceBusy || busy !== ''"
            @click="submitInstance"
          >
            创建实例
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="logsOpen"
      preset="card"
      :title="`运行日志 · ${logsInstance?.instance_id ?? ''}`"
      :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
      @after-leave="onLogsModalClosed"
    >
      <template #header-extra>
        <n-button
          v-if="logsLoading"
          size="tiny"
          tertiary
          data-testid="logs-cancel"
          @click="cancelLogs"
        >
          取消加载
        </n-button>
      </template>
      <n-spin :show="logsLoading">
        <n-alert v-if="logsError" type="error" :bordered="false" class="form-alert" data-testid="logs-error">
          <div class="alert-row">
            <span>{{ logsError }}</span>
            <n-button size="tiny" tertiary @click="retryLogs">重试</n-button>
          </div>
        </n-alert>
        <n-empty v-else-if="logs.length === 0 && !logsLoading" description="暂无日志" />
        <div v-for="(log, index) in logs" :key="`${log.ts}-${index}`" class="log-row">
          <span class="log-time num">{{ fmtTime(log.ts) }}</span>
          <n-tag
            size="small"
            :bordered="false"
            :type="log.level === 'ERROR' ? 'error' : log.level === 'WARNING' ? 'warning' : 'info'"
          >
            {{ log.level }}
          </n-tag>
          <span class="log-message">{{ humanizePendingText(log.message) }}</span>
        </div>
      </n-spin>
    </n-modal>

    <n-modal
      v-model:show="codePreviewOpen"
      preset="card"
      :title="`v${codePreviewVersion?.version ?? '-'} 源码`"
      :style="{ width: 'var(--modal-w-lg)', maxWidth: 'var(--modal-viewport-cap)' }"
    >
      <div class="code-preview-meta num">
        {{ fmtTime(codePreviewVersion?.created_at) }} · {{ codePreviewVersion?.code_hash?.slice(0, 12) ?? "-" }}
      </div>
      <code-editor
        :model-value="codePreviewVersion?.code ?? ''"
        readonly
        height="420px"
        test-id="version-code-content"
      />
      <div v-if="!(codePreviewVersion?.code ?? '').trim()" class="section-hint">该版本没有源码快照。</div>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="codePreviewVersion = null">关闭</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal
      v-model:show="confirmOpen"
      preset="card"
      :title="confirmTitle"
      :style="{ width: 'var(--modal-w-sm)', maxWidth: 'var(--modal-viewport-cap)' }"
      :mask-closable="!confirmBusy"
      :close-on-esc="!confirmBusy"
      :closable="!confirmBusy"
      data-testid="confirm-dialog"
    >
      <div class="confirm-body">
        <div class="confirm-row">
          <span class="confirm-label">策略</span>
          <span class="confirm-value">{{ detail?.name ?? "-" }}</span>
        </div>
        <div class="confirm-row">
          <span class="confirm-label">归属</span>
          <span class="confirm-value">{{ ownerConfirmText }}</span>
        </div>
        <div
          v-if="confirmState?.version !== null && confirmState?.version !== undefined"
          class="confirm-row"
        >
          <span class="confirm-label">版本</span>
          <span class="confirm-value num">v{{ confirmState?.version }}</span>
        </div>
        <div v-if="confirmState?.instanceId" class="confirm-row">
          <span class="confirm-label">实例</span>
          <span class="confirm-value num">{{ confirmState.instanceId }}</span>
        </div>
        <p class="confirm-consequence">{{ confirmConsequence }}</p>
        <n-alert
          v-if="confirmError"
          type="error"
          :bordered="false"
          class="confirm-error"
          data-testid="confirm-error"
        >
          {{ confirmError }}
        </n-alert>
      </div>
      <template #footer>
        <n-space justify="end">
          <n-button
            size="small"
            :disabled="confirmBusy"
            data-testid="confirm-cancel"
            @click="closeConfirm"
          >
            取消
          </n-button>
          <n-button
            size="small"
            type="error"
            :loading="confirmBusy"
            :disabled="confirmBusy"
            data-testid="confirm-accept"
            @click="runConfirm"
          >
            {{ confirmState?.confirmText ?? "确认" }}
          </n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<style scoped>
.strategy-detail {
  padding: 4px 0 24px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.head-left {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}
.page-title {
  font-size: var(--page-title-size);
  font-weight: 600;
}
.page-sub {
  margin-top: 4px;
  font-size: 12px;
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
.detail-layout {
  display: grid;
  grid-template-columns: var(--col-strategy-nav) minmax(0, 1fr) var(--col-rail);
  gap: var(--page-gap);
  align-items: start;
}
.versions-card,
.editor-card,
.actions-card,
.risk-card {
  min-width: 0;
}
.side-column {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.version-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 560px;
  overflow: auto;
}
.version-row {
  padding: 8px;
  border-radius: 8px;
  border: 1px solid transparent;
  cursor: pointer;
}
.version-row:hover {
  background: var(--bg-hover);
}
.version-row.active {
  background: var(--accent-soft);
  border-color: var(--accent);
}
.version-head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.version-tag {
  font-family: var(--font-mono);
  font-size: 12px;
  color: var(--accent);
}
.version-log {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.version-meta {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.version-code-btn {
  margin-left: auto;
}
.code-preview-meta {
  margin-bottom: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.version-actions {
  display: flex;
  gap: 6px;
  margin-top: 6px;
}
.version-hint {
  margin-top: 8px;
}
.editor-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 8px;
}
.editor-title {
  font-size: 15px;
  font-weight: 600;
}
.editor-sub {
  margin-left: 8px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.editor-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.editor-alert {
  margin-bottom: 8px;
}
.params-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-tertiary);
}
.code-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.section-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.section-hint {
  font-size: 11px;
  color: var(--text-tertiary);
}
.schema-item {
  margin-top: 10px;
}
.instance-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.instance-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--border);
}
.instance-main {
  min-width: 0;
}
.instance-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  flex-wrap: wrap;
}
.instance-meta {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.instance-binding {
  font-size: 12px;
  color: var(--text-secondary);
}
.instance-binding-empty {
  color: var(--text-tertiary);
}
.instance-roll-link {
  font-size: 12px;
  color: var(--accent);
  text-decoration: none;
}
.instance-roll-link:hover {
  text-decoration: underline;
}
.instance-error {
  margin-top: 4px;
  font-size: 11px;
  color: var(--error, #e5484d);
}
.action-meta {
  display: flex;
  justify-content: space-between;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--text-secondary);
}
.action-alert {
  margin-top: 10px;
}
.run-check-card {
  min-width: 0;
}
.run-check-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.run-check-running {
  display: flex;
  align-items: center;
  gap: 8px;
}
.run-check-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.run-check-meta {
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-layers {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.run-check-layer {
  display: flex;
  align-items: center;
  gap: 6px;
}
.layer-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: 0 0 6px;
}
.layer-ok {
  background: var(--success);
}
.layer-fail {
  background: var(--error);
}
.layer-na {
  /* 不适用层（IR 的 sandbox）用灰色，避免和“通过”的绿色混淆。 */
  background: var(--text-tertiary);
}
.layer-name {
  color: var(--text-primary);
}
.layer-state {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-sample {
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
.run-check-section {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.run-check-section-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.run-check-error-alert {
  font-size: 12px;
}
.run-check-error-title {
  margin-bottom: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-primary);
}
.run-check-error-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin: 0;
  padding-left: 16px;
}
.run-check-error-item {
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}
.run-check-error-layer {
  display: inline-block;
  margin-right: 6px;
  padding: 0 4px;
  border-radius: 3px;
  background: var(--error-soft);
  color: var(--error);
  font-size: 11px;
}
.run-check-error-msg {
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}
.run-check-error-scope {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-error-next {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.run-check-action {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
}
.run-check-action:last-child {
  border-bottom: none;
}
.run-check-action-text {
  flex: 1;
  min-width: 0;
}
.run-check-logs summary {
  cursor: pointer;
  font-size: 11px;
  color: var(--text-tertiary);
}
.run-check-log {
  display: flex;
  gap: 6px;
  padding: 3px 0;
  font-size: 11px;
  line-height: 1.5;
}
.run-check-log-level {
  flex: 0 0 52px;
  color: var(--text-tertiary);
}
.run-check-log-msg {
  min-width: 0;
  color: var(--text-secondary);
  word-break: break-word;
}
.run-check-empty {
  color: var(--text-tertiary);
  line-height: 1.6;
}
.run-check-hint {
  font-size: 11px;
  color: var(--text-tertiary);
  line-height: 1.5;
}
.form-alert {
  margin-top: 8px;
}
.subscription-block {
  width: 100%;
  max-height: 220px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.subscription-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.sub-symbol {
  width: 160px;
}
.sub-interval {
  width: 150px;
}
.subscription-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.confirm-body {
  font-size: 13px;
}
.confirm-row {
  display: flex;
  gap: 12px;
  padding: 6px 0;
  border-bottom: 1px solid var(--border);
}
.confirm-label {
  flex: 0 0 44px;
  color: var(--text-tertiary);
}
.confirm-value {
  min-width: 0;
  color: var(--text-primary);
  word-break: break-all;
}
.confirm-consequence {
  margin: 10px 0 0;
  color: var(--text-secondary);
  line-height: 1.6;
}
.confirm-error {
  margin-top: 10px;
}
.empty-block {
  padding: 60px 0;
}
.log-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 7px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.log-time {
  flex-shrink: 0;
  color: var(--text-tertiary);
  font-size: 11px;
}
.log-message {
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 1100px) {
  .detail-layout {
    grid-template-columns: 200px minmax(0, 1fr);
  }
  .side-column {
    grid-column: 1 / -1;
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
}
@media (max-width: 760px) {
  .page-head { align-items: flex-start; flex-direction: column; gap: 8px; }
}
@media (max-width: 900px) {
  .detail-layout {
    grid-template-columns: 1fr;
  }
  .side-column {
    grid-template-columns: 1fr;
  }
}

.rules-tab {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.rule-chain {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.chain-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.chain-line {
  margin-top: 4px;
  font-size: 13px;
  color: var(--text-primary);
  line-height: 1.6;
  word-break: break-word;
}
.rule-card {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.rule-card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rule-name {
  font-size: 13px;
  font-weight: 600;
}
.rule-id {
  font-size: 11px;
  color: var(--text-tertiary);
}
.rule-exec {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-secondary);
}
.rule-summary {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-word;
}
.rule-meta {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.rule-block {
  margin-top: 8px;
}
.block-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.block-text {
  margin-top: 3px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.6;
  word-break: break-word;
}
.action-chip {
  display: inline-block;
  margin: 2px 4px 0 0;
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 11px;
  color: var(--text-secondary);
}
.state-table {
  margin-top: 4px;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow-x: auto;
}
.state-row {
  display: grid;
  grid-template-columns: 120px 100px minmax(200px, 1.6fr) minmax(160px, 1fr);
  gap: 8px;
  padding: 6px 8px;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
  min-width: 620px;
}
.state-row:last-child {
  border-bottom: none;
}
.state-head {
  font-size: 11px;
  color: var(--text-tertiary);
  background: var(--bg-surface-2);
}
.plan-meta {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-tertiary);
}
.backtest-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.backtest-row {
  display: grid;
  grid-template-columns: minmax(160px, 1fr) 90px 60px 60px 130px;
  gap: 8px;
  align-items: center;
  padding: 8px;
  border-bottom: 1px solid var(--border);
  border-radius: 6px;
  cursor: pointer;
}
.backtest-row:hover {
  background: var(--bg-hover);
}
.backtest-name {
  font-size: 12px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.muted {
  color: var(--text-tertiary);
}
.schema-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 8px;
}
.schema-list-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}
.schema-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.schema-label {
  min-width: 120px;
  font-weight: 600;
}
.schema-type {
  color: var(--text-tertiary);
}
.schema-desc {
  color: var(--text-secondary);
}
</style>
