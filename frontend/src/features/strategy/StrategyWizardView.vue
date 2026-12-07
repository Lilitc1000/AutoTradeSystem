<script setup lang="ts">
/** B8-D 新建策略向导 `/strategies/new`：全页三步，替代旧 820px 弹窗。
 *
 *  ① 类型与品种 → ② 规则与阶段 → ③ 参数与确认
 *  - 常用策略：单周期 / 方向+触发 / 多阶段（表单生成 PLAN + IR）；也保留后端
 *    常用模板入口（模板 code 由服务端注入，本页不编辑规则）；
 *  - 自定义策略：CodeMirror + PARAM_SCHEMA 定义行 + 必填 STRATEGY_PLAN 元数据，
 *    全程无 JSON 文本域；
 *  - 阶段链是线性 phase 链（无画布）；条件树 AND/OR/NOT 前端只构造结构，
 *    求值以后端为准；
 *  - 保存前先调用 `/plan/validate` / `/ir/validate`；失败保留输入并在向导内
 *    显示中文错误，不把 API JSON 原文当用户文案；
 *  - 校验阻断项与 B8 delta 一致：执行只 `next_open`、无 TTL、末阶段不开仓、
 *    中间阶段不平仓、未声明不伪造。
 */
import { computed, h, nextTick, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import {
  NAlert,
  NButton,
  NCard,
  NDivider,
  NForm,
  NFormItem,
  NInput,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSpin,
  NStep,
  NSteps,
  NTag,
  NTreeSelect,
  useMessage,
  type TreeSelectOption,
} from "naive-ui";
import {
  StrategyApiError,
  strategiesApi,
  type StrategyDetail,
  type StrategyTemplate,
} from "../../api/strategies";
import { marketApi, type InstrumentItem, type LiquidityMeta, type RetailGrade } from "../../api/market";
import CodeEditor from "./components/CodeEditor.vue";
import ParamSchemaEditor from "./components/ParamSchemaEditor.vue";
import StageChainEditor from "./components/StageChainEditor.vue";
import StrategyParamForm from "./components/StrategyParamForm.vue";
import { errorText } from "../../lib/errors";
import {
  buildInstrumentTree,
  buildLiquidityNotice,
  defaultLiquiditySymbols,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
  type InstrumentTreeNode,
} from "../../lib/instrumentGroups";
import {
  buildParamFields,
  buildParamSchema,
  buildParamValues,
  missingParamLabels,
  validateParamValues,
  type ParamDefinitionDraft,
} from "../../lib/paramsSchema";
import {
  EXECUTION_TIMEFRAMES,
  PRESET_LABEL,
  STAGE_ACTION_LABEL,
  TIMEFRAMES,
  TIMEFRAME_LABEL,
  buildCustomPlan,
  buildEntrypoints,
  buildStrategyDraft,
  conditionText,
  makeCustomRule,
  presetDescription,
  presetStages,
  retargetConditionTf,
  strategyChain,
  timeframeOptions,
  validateBasics,
  validateCustomDraft,
  validateStrategyDraft,
  type CustomPlanRuleDraft,
  type DraftIssue,
  type ExecutionTimeframe,
  type PresetKind,
  type StageDraft,
} from "../../lib/strategy_ir";

const router = useRouter();
const message = useMessage();

const DEFAULT_CUSTOM_CODE = [
  "from futures_trading.strategy_sdk import Strategy, Context, Bar",
  "",
  "class Rule1(Strategy):",
  '    name = "rule_1"',
  "",
  "    def on_bar(self, ctx: Context, bar: Bar) -> None:",
  '        ctx.set_phase("观察")',
  '        ctx.set_reason("等待条件")',
  "        # 交易动作统一走 SDK → OrderIntent → 风控：",
  '        # ctx.open(symbol=bar.symbol, direction="LONG", lots="risk")',
  "        # ctx.close(symbol=bar.symbol)",
  "        pass",
].join("\n");

const step = ref(1);
const creationMode = ref<"common" | "custom">("common");
/** 常用策略来源：三种预设或后端模板（`template:<key>`）。 */
const commonSource = ref<string>("single");
const name = ref("");
const submitting = ref(false);
const submitError = ref<string | null>(null);
const showIssues = ref(false);
const checking = ref(false);
const checkState = ref<{ ok: boolean; text: string; warnings: string[] } | null>(null);

/* ---------------- 品种树 ---------------- */
const instruments = ref<InstrumentItem[]>([]);
const liquidityMeta = ref<LiquidityMeta | null>(null);
const instrumentsLoading = ref(false);
const instrumentsError = ref<string | null>(null);
const universeKeys = ref<string[]>([]);
const liquidityNotice = computed(() => buildLiquidityNotice(liquidityMeta.value));
const instrumentTree = computed<TreeSelectOption[]>(
  () => buildInstrumentTree(instruments.value, liquidityMeta.value) as unknown as TreeSelectOption[],
);

function gradeTagType(grade: RetailGrade): "success" | "warning" | "default" {
  if (grade === "HIGH") return "success";
  if (grade === "MEDIUM") return "warning";
  return "default";
}

function renderInstrumentLabel({ option }: { option: TreeSelectOption }) {
  const node = option as unknown as InstrumentTreeNode;
  const label = node.hint ? h("span", { title: node.hint }, node.label) : node.label;
  if (!node.grade || node.grade === "UNKNOWN") return label;
  return h("span", { class: "instrument-label" }, [
    label,
    h(NTag, { size: "tiny", bordered: false, type: gradeTagType(node.grade) }, {
      default: () => node.gradeLabel,
    }),
  ]);
}

async function loadInstruments() {
  instrumentsLoading.value = true;
  instrumentsError.value = null;
  try {
    const resp = await marketApi.instruments();
    instruments.value = resp.instruments;
    liquidityMeta.value = resp.liquidity_meta ?? null;
    if (universeKeys.value.length === 0) {
      universeKeys.value = treeKeysFromSymbols(
        defaultLiquiditySymbols(resp.instruments, resp.liquidity_meta ?? null),
      );
    }
  } catch (e) {
    instrumentsError.value = errorText(e, "品种列表加载失败");
  } finally {
    instrumentsLoading.value = false;
  }
}

const universe = computed(() => symbolsFromTreeKeys(universeKeys.value));

/* ---------------- 常用模板 ---------------- */
const templates = ref<StrategyTemplate[]>([]);
const templatesLoading = ref(false);
const templatesError = ref<string | null>(null);
const templateValues = ref<Record<string, unknown>>({});

async function loadTemplates() {
  if (templatesLoading.value || templates.value.length) return;
  templatesLoading.value = true;
  templatesError.value = null;
  try {
    templates.value = await strategiesApi.templates();
  } catch (e) {
    templatesError.value = errorText(e, "常用模板加载失败");
  } finally {
    templatesLoading.value = false;
  }
}

const selectedTemplate = computed(() => {
  const key = commonSource.value.replace(/^template:/, "");
  if (!commonSource.value.startsWith("template:")) return null;
  return templates.value.find((item) => item.id === key) ?? null;
});
const isTemplate = computed(() => selectedTemplate.value !== null);

const commonOptions = computed(() => [
  ...(["single", "direction", "multi"] as PresetKind[]).map((value) => ({
    label: `预设 · ${PRESET_LABEL[value]}`,
    value,
  })),
  ...templates.value.map((item) => ({
    label: `模板 · ${item.name || item.id}`,
    value: `template:${item.id}`,
  })),
]);

const PRESET_LIST: PresetKind[] = ["single", "direction", "multi"];
const preset = computed<PresetKind>(() =>
  PRESET_LIST.includes(commonSource.value as PresetKind)
    ? (commonSource.value as PresetKind)
    : "single",
);

/* ---------------- 规则与阶段 ---------------- */
const ruleName = ref("主规则");
const trigger = ref("15m");
const contextTf = ref<string | null>(null);
const execution = ref<ExecutionTimeframe>("1m");
const stages = ref<StageDraft[]>(presetStages("single", "15m", null));

const triggerOptions = timeframeOptions(true);
const executionOptions = EXECUTION_TIMEFRAMES.map((value) => ({
  label: TIMEFRAME_LABEL[value],
  value,
}));
const contextOptions = computed(() => [
  { label: "不使用", value: "" },
  ...TIMEFRAMES.map((value) => ({ label: TIMEFRAME_LABEL[value], value })),
]);
const conditionTfOptions = computed(() =>
  [contextTf.value, trigger.value].filter((value): value is string => Boolean(value)),
);

function applyPreset(next: PresetKind) {
  if (next === "direction" && !contextTf.value) contextTf.value = "60m";
  ruleName.value =
    next === "single" ? "单周期规则" : next === "direction" ? "方向+触发规则" : "多阶段规则";
  stages.value = presetStages(next, trigger.value, contextTf.value);
  checkState.value = null;
}

watch(commonSource, (value) => {
  checkState.value = null;
  if (["single", "direction", "multi"].includes(value)) {
    applyPreset(value as PresetKind);
    return;
  }
  const template = selectedTemplate.value;
  if (template) {
    if (!name.value.trim()) name.value = template.name || template.id;
    templateValues.value = { ...(template.default_params ?? {}) };
    void loadTemplates();
  }
});

/**
 * context/trigger 是条件树周期的用户心智入口：预设条件引用旧周期时，
 * 变更后同步改写，避免条件行周期下拉出现空白或与新周期不一致。
 */
function _retargetStages(from: string | null, to: string) {
  if (!from || from === to || creationMode.value !== "common" || isTemplate.value) return;
  stages.value = stages.value.map((stage) => ({
    ...stage,
    condition: retargetConditionTf(stage.condition, from, to),
  }));
}

watch(trigger, (next, previous) => {
  checkState.value = null;
  _retargetStages(previous ?? null, next);
});

watch(contextTf, (next, previous) => {
  checkState.value = null;
  if (creationMode.value !== "common" || isTemplate.value) return;
  if (previous && next) {
    _retargetStages(previous, next);
    return;
  }
  // 取消 context：方向过滤条件不能留在已删除的周期上，回退到 trigger。
  if (previous && !next) _retargetStages(previous, trigger.value);
});

/* ---------------- 自定义策略 ---------------- */
const customCode = ref(DEFAULT_CUSTOM_CODE);
const customDefinitions = ref<ParamDefinitionDraft[]>([]);
const customValues = ref<Record<string, unknown>>({});
const customExecution = ref<ExecutionTimeframe>("1m");
const customEvaluation = ref<string[]>(["15m"]);
const customRules = ref<CustomPlanRuleDraft[]>([makeCustomRule(0)]);

const customSchema = computed(() => buildParamSchema(customDefinitions.value));
const customFields = computed(() =>
  customSchema.value.error ? [] : buildParamFields(customSchema.value.schema),
);

const templateFields = computed(() => buildParamFields(selectedTemplate.value?.params_schema ?? {}));
const templateMissing = computed(() =>
  missingParamLabels(selectedTemplate.value?.params_schema ?? {}),
);

function onTemplateValue(key: string, value: unknown) {
  templateValues.value = { ...templateValues.value, [key]: value };
}

function onCustomValue(key: string, value: unknown) {
  customValues.value = { ...customValues.value, [key]: value };
}

function addCustomRule() {
  if (customRules.value.length >= 64) return;
  customRules.value = [...customRules.value, makeCustomRule(customRules.value.length)];
}

function updateCustomRule(index: number, patch: Partial<CustomPlanRuleDraft>) {
  customRules.value = customRules.value.map((rule, idx) =>
    idx === index ? { ...rule, ...patch } : rule,
  );
}

function removeCustomRule(index: number) {
  if (customRules.value.length <= 1) return;
  customRules.value = customRules.value.filter((_, idx) => idx !== index);
}

/* ---------------- 校验 ---------------- */
const customDraftInput = computed(() => ({
  universe: universe.value,
  execution: customExecution.value,
  evaluation: customEvaluation.value,
  rules: customRules.value,
}));

const issues = computed<DraftIssue[]>(() => {
  if (creationMode.value === "custom") {
    const list = validateCustomDraft(customDraftInput.value, name.value);
    if (!customCode.value.trim()) {
      list.push({ step: 3, field: "code", message: "策略代码不能为空" });
    }
    if (customDefinitions.value.length > 0 && customSchema.value.error) {
      list.push({ step: 3, field: "params", message: customSchema.value.error });
    }
    const fields = customFields.value;
    if (fields.length) {
      const values = buildParamValues(fields, {}, customValues.value);
      const error = validateParamValues(fields, values);
      if (error) list.push({ step: 3, field: "params", message: error });
    }
    return list;
  }
  if (isTemplate.value) {
    const list = validateBasics({ name: name.value, universe: universe.value });
    // 模板创建由后端从模板自动生成 PLAN + entrypoints（kind=CODE），前端不提交 PLAN。
    if (templateMissing.value.length > 0) {
      list.push({ step: 1, message: "该模板有参数缺少显示名称，暂时无法创建" });
    }
    if (templateFields.value.length) {
      const values = buildParamValues(
        templateFields.value,
        selectedTemplate.value?.default_params,
        templateValues.value,
      );
      const error = validateParamValues(templateFields.value, values);
      if (error) list.push({ step: 3, field: "params", message: error });
    }
    return list;
  }
  const input = buildInput();
  return validateStrategyDraft(input, name.value);
});

function issuesFor(target: number): DraftIssue[] {
  return issues.value.filter((issue) => issue.step === target);
}

/** 字段级错误：只在用户尝试下一步/提交后展示，但修好后实时消失。 */
function fieldMessages(field: string): string[] {
  if (!showIssues.value) return [];
  return issues.value.filter((issue) => issue.field === field).map((issue) => issue.message);
}

/** 阶段级错误按 stage id 下发给 StageChainEditor，就近渲染在阶段卡内。 */
const stageFieldIssues = computed(() =>
  (showIssues.value ? issues.value : [])
    .filter((issue) => issue.field?.startsWith("stage-"))
    .map((issue) => ({ field: issue.field as string, message: issue.message })),
);

const issueSummary = computed(() => {
  if (!issues.value.length) return "";
  const steps = [1, 2, 3].filter((target) => issuesFor(target).length > 0);
  return steps
    .map((target) => `第 ${target} 步有 ${issuesFor(target).length} 个问题`)
    .join("；");
});

/* ---------------- 构建 ---------------- */
function buildInput() {
  return {
    ruleName: ruleName.value,
    universe: universe.value,
    trigger: trigger.value,
    context: contextTf.value,
    execution: execution.value,
    stages: stages.value,
  };
}

const built = computed(() => buildStrategyDraft(buildInput()));
const chain = computed(() => strategyChain(buildInput()));
const customPlan = computed(() =>
  buildCustomPlan({
    universe: universe.value,
    execution: customExecution.value,
    evaluation: customEvaluation.value,
    rules: customRules.value,
  }),
);

const universeText = computed(() =>
  universe.value.length ? universe.value.join("、") : "未选择",
);

/* ---------------- 步骤/提交 ---------------- */
function gotoStep(target: number) {
  if (target < 1 || target > 3) return;
  step.value = target;
}

function nextStep() {
  // 前面步骤的未修复错误也阻止前进，避免用户跳步后忘记回填。
  const blocking = issues.value.filter((issue) => issue.step <= step.value);
  if (blocking.length) {
    showIssues.value = true;
    const target = blocking[0];
    if (target) void gotoIssue(target);
    return;
  }
  step.value = Math.min(3, step.value + 1);
}

function prevStep() {
  step.value = Math.max(1, step.value - 1);
}

/** 跳到问题所在步骤，并滚动/高亮到就近字段（字段不存在时只切步骤）。 */
async function gotoIssue(issue: DraftIssue) {
  gotoStep(issue.step);
  showIssues.value = true;
  if (!issue.field) return;
  await nextTick();
  const selector = `[data-issue-field="${issue.field.replace(/"/g, '\\"')}"]`;
  const element = document.querySelector<HTMLElement>(selector);
  if (!element) return;
  element.scrollIntoView?.({ block: "center", behavior: "smooth" });
  element.classList.add("issue-target");
  window.setTimeout(() => element.classList.remove("issue-target"), 2200);
}

function _friendlyError(e: unknown): string {
  if (e instanceof StrategyApiError) {
    if (/^API /.test(e.message)) return "保存失败，请检查输入后重试";
    return e.message;
  }
  return errorText(e, "保存失败，请检查输入后重试");
}

function _pathStep(path: string | null): number | null {
  if (!path) return null;
  const pointer = path.startsWith("/") ? path : `/${path}`;
  // 服务端 JSON Pointer → 输入所在步骤；先判更具体的 /plan/universe 等。
  if (
    pointer.startsWith("/name") ||
    pointer.startsWith("/universe") ||
    pointer.startsWith("/plan/universe")
  ) {
    return 1;
  }
  if (
    pointer.startsWith("/rules") ||
    pointer.startsWith("/ir") ||
    pointer.startsWith("/plan/rules") ||
    pointer.startsWith("/timeframes") ||
    pointer.startsWith("/plan/timeframes") ||
    pointer.startsWith("/execution")
  ) {
    return 2;
  }
  if (
    pointer.startsWith("/params") ||
    pointer.startsWith("/code") ||
    pointer.startsWith("/entrypoint") ||
    pointer.startsWith("/plan/params")
  ) {
    return 3;
  }
  return null;
}

/** 服务端 JSON Pointer → 就近字段锚点（能映射的才滚动，不猜未知路径）。 */
function _pathField(path: string | null): string | null {
  if (!path) return null;
  const pointer = path.startsWith("/") ? path : `/${path}`;
  if (pointer === "/universe" || pointer === "/plan/universe") return "universe";
  if (pointer === "/name" || pointer === "/plan/name") return "name";
  if (pointer.includes("/timeframes/execution") || pointer.endsWith("/execution")) {
    return "execution";
  }
  if (pointer.includes("/timeframes")) return "trigger";
  if (pointer.includes("/params")) return "params";
  if (pointer.includes("/code") || pointer.includes("/entrypoint")) return "code";
  return null;
}

async function checkDraft() {
  if (checking.value) return;
  checkState.value = null;
  // 校验是全局动作：任一输入步骤有问题都先定位，不在第 3 步“假装通过”。
  if (issues.value.length) {
    showIssues.value = true;
    const first = issues.value[0];
    if (first) await gotoIssue(first);
    return;
  }
  checking.value = true;
  try {
    if (creationMode.value === "custom") {
      const result = await strategiesApi.planValidate(
        customPlan.value,
        "custom_code",
        buildEntrypoints(customRules.value),
      );
      checkState.value = {
        ok: true,
        text: `PLAN 校验通过（${result.plan_hash.slice(0, 12)}）`,
        warnings: (result.warnings ?? []).map((item) => item.message ?? "").filter(Boolean),
      };
    } else if (!isTemplate.value) {
      const result = await strategiesApi.irValidate(built.value.plan, built.value.ir as unknown as Record<string, unknown>);
      checkState.value = {
        ok: true,
        text: `PLAN + IR 校验通过（compiled ${result.compiled_hash.slice(0, 12)}）`,
        warnings: (result.warnings ?? []).map((item) => item.message ?? "").filter(Boolean),
      };
    } else {
      checkState.value = { ok: true, text: "模板策略由服务端校验，可直接创建。", warnings: [] };
    }
  } catch (e) {
    checkState.value = { ok: false, text: _friendlyError(e), warnings: [] };
  } finally {
    checking.value = false;
  }
}

async function submit() {
  if (submitting.value) return;
  submitError.value = null;
  if (issues.value.length) {
    showIssues.value = true;
    const first = issues.value[0];
    if (first) await gotoIssue(first);
    return;
  }
  submitting.value = true;
  try {
    let created: StrategyDetail;
    if (creationMode.value === "custom") {
      const params = buildParamValues(customFields.value, {}, customValues.value);
      const plan = customPlan.value;
      const entrypoints = buildEntrypoints(customRules.value);
      await strategiesApi.planValidate(plan, "custom_code", entrypoints);
      created = await strategiesApi.createCode({
        name: name.value.trim(),
        mode: "CODE",
        plan,
        entrypoints,
        source_code: customCode.value,
        params_schema: customSchema.value.schema,
        params,
      });
    } else if (isTemplate.value) {
      const template = selectedTemplate.value;
      if (!template) throw new Error("请选择常用模板");
      const params = buildParamValues(
        templateFields.value,
        template.default_params,
        templateValues.value,
      );
      created = await strategiesApi.createFromTemplate({
        template_key: template.id,
        name: name.value.trim(),
        universe: universe.value,
        params,
      });
    } else {
      const plan = built.value.plan;
      const ir = built.value.ir;
      await strategiesApi.irValidate(plan, ir as unknown as Record<string, unknown>);
      created = await strategiesApi.createIr({
        name: name.value.trim(),
        mode: "IR",
        plan,
        ir: ir as unknown as Record<string, unknown>,
        universe: universe.value,
      });
    }
    message.success("策略已创建，版本 1 已冻结");
    await router.push(`/strategies/${encodeURIComponent(created.strategy_id)}`);
  } catch (e) {
    submitError.value = _friendlyError(e);
    if (e instanceof StrategyApiError) {
      const target = _pathStep(e.path);
      const field = _pathField(e.path);
      if (target) {
        const issue: DraftIssue = {
          step: target as 1 | 2 | 3,
          message: submitError.value,
          ...(field ? { field } : {}),
        };
        await gotoIssue(issue);
      }
    }
  } finally {
    submitting.value = false;
  }
}

onMounted(async () => {
  await Promise.all([loadInstruments(), loadTemplates()]);
});
</script>

<template>
  <div class="wizard">
    <div class="page-head">
      <div class="head-left">
        <n-button
          size="small"
          quaternary
          :disabled="submitting"
          data-testid="wizard-back"
          @click="router.push('/strategies')"
        >
          ← 策略库
        </n-button>
        <div>
          <div class="page-title">新建策略</div>
          <div class="page-sub">类型与品种 → 规则与阶段 → 参数与确认</div>
        </div>
      </div>
    </div>

    <n-steps :current="step" size="small" class="wizard-steps">
      <n-step title="类型与品种" description="常用预设 / 自定义代码" />
      <n-step title="规则与阶段" description="条件树 / 线性阶段链" />
      <n-step title="参数与确认" description="只读链路 / 参数表单" />
    </n-steps>

    <n-alert
      v-if="showIssues && issues.length"
      type="warning"
      :bordered="false"
      class="page-alert"
      data-testid="wizard-issue-summary"
    >
      <div class="issue-head">{{ issueSummary }}</div>
      <div
        v-for="(issue, index) in issues"
        :key="`${issue.step}-${index}`"
        class="issue-row"
        role="button"
        tabindex="0"
        @click="gotoIssue(issue)"
        @keydown.enter="gotoIssue(issue)"
      >
        第 {{ issue.step }} 步：{{ issue.message }}
      </div>
    </n-alert>

    <n-alert
      v-if="submitError"
      type="error"
      :bordered="false"
      class="page-alert"
      data-testid="wizard-submit-error"
    >
      {{ submitError }}
    </n-alert>

    <n-card class="wizard-card">
      <n-spin :show="submitting">
        <!-- ① 类型与品种 -->
        <div v-if="step === 1" class="step-body">
          <n-form label-placement="top" size="small">
            <n-form-item label="创建方式">
              <n-radio-group v-model:value="creationMode" size="small" data-testid="wizard-mode">
                <n-radio-button value="common">常用策略</n-radio-button>
                <n-radio-button value="custom">自定义策略</n-radio-button>
              </n-radio-group>
            </n-form-item>

            <template v-if="creationMode === 'common'">
              <n-form-item label="常用策略来源">
                <n-select
                  v-model:value="commonSource"
                  :options="commonOptions"
                  :loading="templatesLoading"
                  data-testid="wizard-common-source"
                />
              </n-form-item>
              <n-alert v-if="templatesError" type="warning" :bordered="false" class="page-alert">
                <div class="alert-row">
                  <span>{{ templatesError }}</span>
                  <n-button size="tiny" tertiary @click="loadTemplates">重试</n-button>
                </div>
              </n-alert>
              <div v-if="!isTemplate" class="preset-grid">
                <button
                  v-for="item in PRESET_LIST"
                  :key="item"
                  type="button"
                  class="preset-card"
                  :class="{ active: preset === item }"
                  :data-testid="`wizard-preset-${item}`"
                  @click="commonSource = item"
                >
                  <span class="preset-name">{{ PRESET_LABEL[item] }}</span>
                  <span class="preset-desc">{{ presetDescription(item) }}</span>
                </button>
              </div>
              <div v-else class="template-note">
                {{ selectedTemplate?.description || "模板策略由服务端内置规则与 PLAN。" }}
              </div>
              <n-alert v-if="isTemplate" type="info" :bordered="false" class="page-alert">
                模板策略由服务端自动生成 STRATEGY_PLAN 与代码入口（kind=CODE），无需在此填写规则或 PLAN。
              </n-alert>
            </template>
            <div v-else class="mode-hint">
              自定义策略使用 CodeMirror 编辑代码，并必须填写 PLAN 元数据；不出现规则/条件/状态机表单，也没有 JSON 文本域。
            </div>

            <n-form-item label="策略名称" required :data-issue-field="'name'">
              <n-input
                v-model:value="name"
                maxlength="40"
                show-count
                placeholder="例如：15m 趋势 + 60m 过滤"
                data-testid="wizard-name"
              />
              <div v-for="(message, index) in fieldMessages('name')" :key="index" class="field-error">
                {{ message }}
              </div>
            </n-form-item>

            <n-form-item label="品种" required>
              <div class="field-block" data-issue-field="universe">
                <n-tree-select
                  v-model:value="universeKeys"
                  :options="instrumentTree"
                  :render-label="renderInstrumentLabel"
                  multiple
                  checkable
                  check-strategy="child"
                  default-expand-all
                  filterable
                  :loading="instrumentsLoading"
                  placeholder="按 50 万门槛 / 10 万门槛 / 散户可做 / 数据不足 分组选择"
                  data-testid="wizard-instruments"
                  style="width: 100%"
                />
                <div v-if="instrumentsError" class="field-error">
                  {{ instrumentsError }}
                  <n-button size="tiny" tertiary @click="loadInstruments">重试</n-button>
                </div>
                <n-alert v-if="liquidityNotice" type="warning" :bordered="false" class="liquidity-notice">
                  {{ liquidityNotice }}
                </n-alert>
                <div class="field-hint">
                  散户组高/中评级默认勾选；门槛组不默认。全部品种均可手动勾选，不支持逗号文本输入。
                </div>
                <div v-for="(message, index) in fieldMessages('universe')" :key="index" class="field-error">
                  {{ message }}
                </div>
              </div>
            </n-form-item>
          </n-form>
        </div>

        <!-- ② 规则与阶段 -->
        <div v-else-if="step === 2" class="step-body">
          <template v-if="isTemplate">
            <n-alert type="info" :bordered="false" class="page-alert">
              模板策略已内置规则与执行方式，本页不编辑阶段链；参数在下一步填写。
            </n-alert>
            <div class="rule-grid">
              <div class="rule-item"><span class="rule-label">模板</span><span>{{ selectedTemplate?.name }}</span></div>
              <div class="rule-item"><span class="rule-label">说明</span><span>{{ selectedTemplate?.description || "—" }}</span></div>
              <div class="rule-item"><span class="rule-label">品种</span><span>{{ universeText }}</span></div>
            </div>
          </template>

          <template v-else-if="creationMode === 'custom'">
            <div class="rule-grid">
              <label class="rule-item" data-issue-field="evaluation">
                <span class="rule-label">评估周期（可多选）</span>
                <n-select
                  v-model:value="customEvaluation"
                  :options="triggerOptions"
                  multiple
                  size="small"
                  data-testid="wizard-custom-evaluation"
                />
              </label>
              <label class="rule-item" data-issue-field="execution">
                <span class="rule-label">执行周期</span>
                <n-select
                  v-model:value="customExecution"
                  :options="executionOptions"
                  size="small"
                  data-testid="wizard-custom-execution"
                />
              </label>
            </div>
            <n-alert type="info" :bordered="false" class="page-alert">
              PLAN 是只读的执行元数据（规则 id / 名称 / 摘要 / 执行周期），不参与执行；规则 id 必须与代码入口一一对应。
            </n-alert>

            <div class="custom-rules">
              <div class="rules-head">
                <span class="section-label">STRATEGY_PLAN 规则</span>
                <n-button size="tiny" tertiary @click="addCustomRule">添加规则</n-button>
              </div>
              <div v-for="(rule, index) in customRules" :key="index" class="custom-rule-row">
                <n-input
                  :value="rule.id"
                  size="small"
                  placeholder="规则 id（小写字母开头）"
                  class="id-input"
                  :data-testid="`custom-rule-id-${index}`"
                  @update:value="(value: string) => updateCustomRule(index, { id: value })"
                />
                <n-input
                  :value="rule.name"
                  size="small"
                  placeholder="规则名称"
                  @update:value="(value: string) => updateCustomRule(index, { name: value })"
                />
                <n-input
                  :value="rule.entrypoint"
                  size="small"
                  placeholder="代码入口类名"
                  class="entry-input"
                  @update:value="(value: string) => updateCustomRule(index, { entrypoint: value })"
                />
                <n-button
                  size="tiny"
                  text
                  type="error"
                  :disabled="customRules.length <= 1"
                  @click="removeCustomRule(index)"
                >
                  移除
                </n-button>
                <n-input
                  :value="rule.summary"
                  size="small"
                  type="textarea"
                  :autosize="{ minRows: 1, maxRows: 3 }"
                  placeholder="规则摘要（≤500 字，不参与执行）"
                  class="summary-input"
                  @update:value="(value: string) => updateCustomRule(index, { summary: value })"
                />
              </div>
            </div>

            <div class="fixed-hint">
              信号在评估周期闭合 bar 产生；订单在下一根执行周期开盘执行。
            </div>
            <n-divider />
            <div class="section-label" data-issue-field="code">策略代码</div>
            <code-editor v-model="customCode" height="400px" />
            <div v-for="(message, index) in fieldMessages('code')" :key="index" class="field-error">
              {{ message }}
            </div>
            <div class="field-hint code-hint">
              建议在关键节点调用 <code>ctx.set_phase("阶段名")</code> 与 <code>ctx.set_reason("原因")</code>；
              未声明阶段时，监控页显示“未声明”，不展示时间线。交易动作只能走 SDK → OrderIntent → 风控。
            </div>
            <div class="condition-block" data-issue-field="params">
              <div class="section-label">参数定义（PARAM_SCHEMA）</div>
              <param-schema-editor v-model="customDefinitions" />
              <div v-for="(message, index) in fieldMessages('params')" :key="index" class="field-error">
                {{ message }}
              </div>
            </div>
          </template>

          <template v-else>
            <div class="rule-grid">
              <label class="rule-item" data-issue-field="ruleName">
                <span class="rule-label">规则名</span>
                <n-input
                  v-model:value="ruleName"
                  size="small"
                  maxlength="40"
                  data-testid="wizard-rule-name"
                />
                <span
                  v-for="(message, index) in fieldMessages('ruleName')"
                  :key="index"
                  class="field-error"
                >{{ message }}</span>
              </label>
              <label class="rule-item" data-issue-field="context">
                <span class="rule-label">context 周期（可选）</span>
                <n-select
                  :value="contextTf ?? ''"
                  :options="contextOptions"
                  size="small"
                  data-testid="wizard-context"
                  @update:value="(value: string) => (contextTf = value || null)"
                />
                <span
                  v-for="(message, index) in fieldMessages('context')"
                  :key="index"
                  class="field-error"
                >{{ message }}</span>
              </label>
              <label class="rule-item" data-issue-field="trigger">
                <span class="rule-label">trigger 周期（必填）</span>
                <n-select
                  v-model:value="trigger"
                  :options="triggerOptions"
                  size="small"
                  data-testid="wizard-trigger"
                />
                <span
                  v-for="(message, index) in fieldMessages('trigger')"
                  :key="index"
                  class="field-error"
                >{{ message }}</span>
              </label>
              <label class="rule-item" data-issue-field="execution">
                <span class="rule-label">执行周期（必填）</span>
                <n-select
                  v-model:value="execution"
                  :options="executionOptions"
                  size="small"
                  data-testid="wizard-execution"
                />
                <span
                  v-for="(message, index) in fieldMessages('execution')"
                  :key="index"
                  class="field-error"
                >{{ message }}</span>
              </label>
            </div>
            <div class="fixed-hint">
              信号在 trigger 周期闭合 bar 产生；订单在下一根执行周期开盘执行。
            </div>

            <div class="execution-banner">
              <span class="banner-dot" />
              执行时点：{{ TIMEFRAME_LABEL[execution] }} 下一根开盘（next_open）；不设等待根数 / TTL。
            </div>

            <stage-chain-editor
              v-model="stages"
              :multi="preset === 'multi' || stages.length > 1"
              :tf-options="conditionTfOptions"
              :issues="stageFieldIssues"
            />
          </template>
        </div>

        <!-- ③ 参数与确认 -->
        <div v-else class="step-body">
          <div class="confirm-chain">
            <div class="section-label">执行链路（只读）</div>
            <div v-if="isTemplate" class="chain-text">{{ selectedTemplate?.name }} · 模板内置规则</div>
            <div v-else-if="creationMode === 'custom'" class="chain-text">
              {{ customRules.map((rule) => rule.id).join(" / ") }} → {{ TIMEFRAME_LABEL[customExecution] }} 下一根开盘执行
            </div>
            <div v-else class="chain-text">{{ chain.join(" → ") }}</div>
            <div v-if="!isTemplate" class="plan-preview num">
              <template v-if="creationMode === 'custom'">
                PLAN · custom_code · 品种 {{ universeText }} · 评估 {{ customEvaluation.join(" / ") || "未选择" }}
                → 执行 {{ customExecution }} · 规则 {{ customRules.length }} 条
              </template>
              <template v-else>
                PLAN · form_generated · 品种 {{ universeText }} · 评估 {{ built.ruleTimeframes.join(" / ") }}
                → 执行 {{ execution }} · 规则 1 条
              </template>
            </div>
          </div>

          <div class="rule-grid confirm-grid">
            <div class="rule-item"><span class="rule-label">策略名称</span><span>{{ name || "未填写" }}</span></div>
            <div class="rule-item"><span class="rule-label">品种</span><span class="num">{{ universeText }}</span></div>
            <div class="rule-item">
              <span class="rule-label">规则摘要</span>
              <span v-if="isTemplate">{{ selectedTemplate?.description || "模板内置" }}</span>
              <span v-else-if="creationMode === 'custom'">{{ customRules.length }} 条 PLAN 规则</span>
              <span v-else>
                {{ ruleName }} · {{ stages.map((stage) => `${stage.name}（${STAGE_ACTION_LABEL[stage.action]}）`).join(" → ") }}
              </span>
            </div>
            <div class="rule-item">
              <span class="rule-label">执行方式</span>
              <span v-if="!isTemplate">
                {{ TIMEFRAME_LABEL[creationMode === 'custom' ? customExecution : execution] }} 下一根开盘
              </span>
              <span v-else>模板内置</span>
            </div>
          </div>

          <template v-if="!isTemplate && creationMode !== 'custom'">
            <div class="condition-block">
              <div class="section-label">阶段条件预览</div>
              <div v-for="(stage, index) in stages" :key="stage.id" class="condition-row">
                <span class="stage-chip">[{{ index + 1 }} {{ stage.name }}]</span>
                <span class="condition-text">{{ conditionText(stage.condition) }}</span>
              </div>
            </div>
          </template>

          <template v-if="creationMode === 'common' && !isTemplate">
            <div class="section-label param-title">参数</div>
            <div class="param-empty">该策略使用固定指标参数，无额外参数需要填写。</div>
          </template>

          <template v-if="isTemplate">
            <div class="section-label param-title">参数（只显示显示名称）</div>
            <strategy-param-form
              v-if="templateFields.length"
              :fields="templateFields"
              :values="templateValues"
              @change="onTemplateValue"
            />
            <div v-else class="param-empty">该模板无需填写参数。</div>
          </template>

          <template v-if="creationMode === 'custom'">
            <div class="section-label param-title">代码摘要</div>
            <div class="code-summary num">
              {{ customCode.split("\n").length }} 行 · 入口 {{ customRules.length }} 个 · 参数 {{ customFields.length }} 个
            </div>
            <div class="section-label param-title">PLAN 元数据</div>
            <div v-for="rule in customRules" :key="rule.id" class="plan-row num">
              <span>{{ rule.id }}</span>
              <span>{{ rule.name }}</span>
              <span>{{ rule.entrypoint }}</span>
            </div>
            <div class="section-label param-title">参数值（只显示显示名称）</div>
            <strategy-param-form
              v-if="customFields.length"
              :fields="customFields"
              :values="customValues"
              @change="onCustomValue"
            />
            <div v-else class="param-empty">尚未添加参数。</div>
          </template>

          <n-divider />
          <div class="check-row">
            <n-button size="small" :loading="checking" data-testid="wizard-check" @click="checkDraft">
              校验
            </n-button>
            <span v-if="checkState" class="check-text" :class="checkState.ok ? 'text-ok' : 'text-error'">
              {{ checkState.text }}
            </span>
          </div>
          <n-alert
            v-if="checkState && checkState.warnings.length"
            type="info"
            :bordered="false"
            class="page-alert"
          >
            <div v-for="(warning, index) in checkState.warnings" :key="index">{{ warning }}</div>
          </n-alert>
        </div>
      </n-spin>
    </n-card>

    <div class="wizard-actions">
      <n-space justify="space-between" align="center">
        <n-button size="small" :disabled="step === 1 || submitting" @click="prevStep">上一步</n-button>
        <n-space :size="8">
          <n-button size="small" :disabled="submitting" @click="router.push('/strategies')">取消</n-button>
          <n-button
            v-if="step < 3"
            size="small"
            type="primary"
            data-testid="wizard-next"
            @click="nextStep"
          >
            下一步
          </n-button>
          <n-button
            v-else
            size="small"
            type="primary"
            :loading="submitting"
            data-testid="wizard-submit"
            @click="submit"
          >
            创建策略
          </n-button>
        </n-space>
      </n-space>
    </div>
  </div>
</template>

<style scoped>
.wizard {
  max-width: 980px;
  margin: 0 auto;
  padding: 4px 0 88px;
}
.page-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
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
.wizard-steps {
  margin-bottom: 14px;
}
.wizard-card {
  min-height: 360px;
}
.step-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.page-alert {
  margin-bottom: 8px;
}
.issue-head {
  margin-bottom: 4px;
  font-weight: 600;
}
.issue-row {
  padding: 3px 0;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}
.issue-row:hover {
  color: var(--accent);
}
.issue-target {
  outline: 1px solid var(--accent);
  outline-offset: 3px;
  border-radius: 4px;
}
.mode-hint {
  margin: -2px 0 12px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.preset-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 10px;
}
.preset-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px;
  text-align: left;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface-2);
  color: var(--text-primary);
  cursor: pointer;
}
.preset-card.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.preset-name {
  font-size: 13px;
  font-weight: 600;
}
.preset-desc {
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-tertiary);
}
.template-note {
  margin-bottom: 10px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.field-block {
  width: 100%;
}
.field-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-tertiary);
}
.field-error {
  margin-top: 4px;
  font-size: 12px;
  color: var(--error, #e5484d);
}
.liquidity-notice {
  margin-top: 6px;
}
.rule-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.rule-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.rule-label {
  font-size: 11px;
  color: var(--text-tertiary);
}
.fixed-hint {
  margin-top: 2px;
  padding: 8px 10px;
  border-left: 3px solid var(--accent);
  background: var(--accent-soft);
  border-radius: 4px;
  font-size: 12px;
  color: var(--text-secondary);
}
.execution-banner {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.banner-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
}
.section-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.condition-block {
  margin-top: 6px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.condition-row {
  display: flex;
  gap: 8px;
  align-items: baseline;
  font-size: 12px;
  color: var(--text-secondary);
}
.stage-chip {
  flex-shrink: 0;
  color: var(--accent);
}
.condition-text {
  word-break: break-word;
  line-height: 1.5;
}
.custom-rules {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.rules-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.custom-rule-row {
  display: grid;
  grid-template-columns: 150px minmax(120px, 1fr) 150px auto;
  gap: 6px;
  padding: 8px;
  border: 1px solid var(--border);
  border-radius: 6px;
}
.id-input,
.entry-input {
  min-width: 0;
}
.summary-input {
  grid-column: 1 / -1;
}
.code-hint {
  line-height: 1.6;
}
.param-title {
  margin: 4px 0 6px;
}
.param-empty {
  font-size: 12px;
  color: var(--text-tertiary);
}
.code-summary {
  font-size: 11px;
  color: var(--text-tertiary);
}
.plan-row {
  display: grid;
  grid-template-columns: 150px minmax(120px, 1fr) 150px;
  gap: 8px;
  padding: 4px 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.confirm-chain {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.plan-preview {
  margin-top: 6px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.chain-text {
  margin-top: 6px;
  font-size: 14px;
  color: var(--text-primary);
  line-height: 1.6;
  word-break: break-word;
}
.confirm-grid {
  margin-top: 4px;
}
.check-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.check-text {
  font-size: 12px;
}
.text-ok {
  color: var(--success, #2f9e62);
}
.text-error {
  color: var(--error, #e5484d);
}
.wizard-actions {
  position: sticky;
  bottom: 0;
  margin-top: 12px;
  padding: 10px 0;
  background: var(--bg-page);
  border-top: 1px solid var(--border);
}
.alert-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.num {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 760px) {
  .preset-grid,
  .rule-grid {
    grid-template-columns: 1fr;
  }
  .custom-rule-row {
    grid-template-columns: 1fr;
  }
  .plan-row {
    grid-template-columns: 1fr;
  }
  .page-head {
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
  }
}
</style>
