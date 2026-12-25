/** 新建策略向导的状态与提交编排（页面壳只保留步骤布局）。
 *
 *  职责：三步向导的品种树/模板/预设/自定义代码状态、校验与提交全部在此；
 *  常用策略生成 PLAN + IR，自定义策略生成 CODE + PLAN 元数据，模板由服务端生成。
 *
 *  关键约束：
 *  - 保存前先调用 /plan/validate 或 /ir/validate；失败保留输入并显示中文错误；
 *  - 校验是全局动作：任一输入步骤有问题都先定位，不在第 3 步「假装通过」；
 *  - 阶段链是线性 phase 链，条件树只构造结构，求值以后端为准；
 *  - 执行只 next_open，不生成 TTL/等待根数字段。
 */

import { computed, h, nextTick, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { NTag, useMessage, type TreeSelectOption } from "naive-ui";
import { StrategyApiError, strategiesApi, type StrategyDetail, type StrategyTemplate } from "../../../api/strategies";
import {
  ROLLING_FIELD_KEYS,
  ROLLING_TEMPLATE_AUTO_UNSUPPORTED_TEXT,
  rollingPlanPreviewText,
  rollingPolicySummary,
  type RollingUniversePolicy,
  type UniverseSource,
} from "../../../lib/rollingUniverse";
import { useRollingUniverseDraft } from "./useRollingUniverseDraft";
import { marketApi, type InstrumentItem, type LiquidityMeta, type RetailGrade } from "../../../api/market";
import { errorText } from "../../../lib/errors";
import {
  buildInstrumentTree,
  buildLiquidityNotice,
  defaultLiquiditySymbols,
  symbolsFromTreeKeys,
  treeKeysFromSymbols,
  type InstrumentTreeNode,
} from "../../../lib/instrumentGroups";
import {
  buildParamFields,
  buildParamSchema,
  buildParamValues,
  missingParamLabels,
  validateParamValues,
  type ParamDefinitionDraft,
} from "../../../lib/paramsSchema";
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
} from "../../../lib/strategy_ir";

const DEFAULT_CUSTOM_CODE = [
  "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar",
  "",
  "class Rule1(Strategy):",
  '    name = "rule_1"',
  "",
  "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:",
  '        ctx.set_phase("观察")',
  '        ctx.set_reason("等待条件")',
  "        # 交易动作统一走 SDK → OrderIntent → 风控：",
  '        # ctx.open(symbol=bar.symbol, direction="LONG", lots="risk")',
  "        # ctx.close(symbol=bar.symbol)",
  "        pass",
].join("\n");

const PRESET_LIST: PresetKind[] = ["single", "direction", "multi"];

/** 向导草稿输入（常用策略构建用，规则名/品种/周期/阶段）。 */
interface WizardBuildInput {
  ruleName: string;
  universe: string[];
  universeMode: "manual" | "auto";
  autoPolicy: RollingUniversePolicy | null;
  trigger: string;
  context: string | null;
  execution: string;
  stages: StageDraft[];
}

export function useStrategyWizard() {
  const router = useRouter();
  const message = useMessage();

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

  /* ---------------- 自动跟踪草稿与参考名单 ---------------- */
  const rolling = useRollingUniverseDraft();
  const isAutoUniverse = computed(() => rolling.source.value === "auto");

  function setUniverseSource(value: UniverseSource): void {
    if (rolling.source.value === value) return;
    checkState.value = null;
    rolling.setSource(value);
  }

  /* ---------------- 品种树 ---------------- */
  const instruments = ref<InstrumentItem[]>([]);
  const liquidityMeta = ref<LiquidityMeta | null>(null);
  const instrumentsLoading = ref(false);
  const instrumentsError = ref<string | null>(null);
  const universeKeys = ref<string[]>([]);
  const liquidityNotice = computed(() => buildLiquidityNotice(liquidityMeta.value));
  const instrumentTree = computed<TreeSelectOption[]>(() => buildInstrumentTree(instruments.value) as unknown as TreeSelectOption[]);

  function gradeTagType(grade: RetailGrade): "success" | "warning" | "default" {
    if (grade === "HIGH") return "success";
    if (grade === "MEDIUM") return "warning";
    return "default";
  }

  function renderInstrumentLabel({ option }: { option: TreeSelectOption }) {
    const node = option as unknown as InstrumentTreeNode;
    const base = node.hint ? h("span", { title: node.hint }, node.label) : node.label;
    if (!node.grade || node.grade === "UNKNOWN") return base;
    // 徽标参数单独构造：与回测弹窗的树渲染保持同源语义，但避免复制整段表达式。
    const badge = h(NTag, { size: "tiny", bordered: false, type: gradeTagType(node.grade) }, { default: () => node.gradeLabel });
    return h("span", { class: "instrument-label" }, [base, badge]);
  }

  async function loadInstruments() {
    instrumentsLoading.value = true;
    instrumentsError.value = null;
    try {
      const resp = await marketApi.instruments();
      instruments.value = resp.instruments;
      liquidityMeta.value = resp.liquidity_meta;
      if (universeKeys.value.length === 0) {
        universeKeys.value = treeKeysFromSymbols(defaultLiquiditySymbols(resp.instruments, resp.liquidity_meta));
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
  const templateAutoBlocked = computed(() => isTemplate.value && isAutoUniverse.value);

  const commonOptions = computed(() => [
    ...PRESET_LIST.map((value) => ({
      label: `预设 · ${PRESET_LABEL[value]}`,
      value,
    })),
    ...templates.value.map((item) => ({
      label: `模板 · ${item.name || item.id}`,
      value: `template:${item.id}`,
    })),
  ]);

  const preset = computed<PresetKind>(() => (PRESET_LIST.includes(commonSource.value as PresetKind) ? (commonSource.value as PresetKind) : "single"));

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
  const contextOptions = computed(() => [{ label: "不使用", value: "" }, ...TIMEFRAMES.map((value) => ({ label: TIMEFRAME_LABEL[value], value }))]);
  const conditionTfOptions = computed(() => [contextTf.value, trigger.value].filter((value): value is string => Boolean(value)));

  function applyPreset(next: PresetKind) {
    if (next === "direction" && !contextTf.value) contextTf.value = "60m";
    ruleName.value = next === "single" ? "单周期规则" : next === "direction" ? "方向+触发规则" : "多阶段规则";
    stages.value = presetStages(next, trigger.value, contextTf.value);
    checkState.value = null;
  }

  watch(commonSource, (value) => {
    checkState.value = null;
    if (PRESET_LIST.includes(value as PresetKind)) {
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
  const customFields = computed(() => (customSchema.value.error ? [] : buildParamFields(customSchema.value.schema)));

  const templateFields = computed(() => buildParamFields(selectedTemplate.value?.params_schema ?? {}));
  const templateMissing = computed(() => missingParamLabels(selectedTemplate.value?.params_schema ?? {}));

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
    customRules.value = customRules.value.map((rule, idx) => (idx === index ? { ...rule, ...patch } : rule));
  }

  function removeCustomRule(index: number) {
    if (customRules.value.length <= 1) return;
    customRules.value = customRules.value.filter((_, idx) => idx !== index);
  }

  /* ---------------- 校验 ---------------- */
  const customDraftInput = computed(() => ({
    universe: universe.value,
    universeMode: rolling.source.value,
    autoPolicy: rolling.validPolicy.value,
    execution: customExecution.value,
    evaluation: customEvaluation.value,
    rules: customRules.value,
  }));

  /** 自动跟踪条件的字段级问题（步骤 1）；手动来源不产生。 */
  function _rollingIssues(): DraftIssue[] {
    if (!isAutoUniverse.value) return [];
    return rolling.issues.value.map((item) => ({ step: 1 as const, field: item.field, message: item.message }));
  }

  const issues = computed<DraftIssue[]>(() => {
    if (creationMode.value === "custom") {
      const list = [..._rollingIssues(), ...validateCustomDraft(customDraftInput.value, name.value)];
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
      const list = validateBasics({ name: name.value, universe: universe.value, universeMode: isAutoUniverse.value ? "auto" : "manual" });
      if (isAutoUniverse.value) list.push(..._rollingIssues(), { step: 1, field: "universe_source", message: ROLLING_TEMPLATE_AUTO_UNSUPPORTED_TEXT });
      // 模板创建由后端从模板自动生成 PLAN + entrypoints（kind=CODE），前端不提交 PLAN。
      if (templateMissing.value.length > 0) {
        list.push({ step: 1, message: "该模板有参数缺少显示名称，暂时无法创建" });
      }
      if (templateFields.value.length) {
        const values = buildParamValues(templateFields.value, selectedTemplate.value?.default_params, templateValues.value);
        const error = validateParamValues(templateFields.value, values);
        if (error) list.push({ step: 3, field: "params", message: error });
      }
      return list;
    }
    const input = buildInput();
    return [..._rollingIssues(), ...validateStrategyDraft(input, name.value)];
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
    return steps.map((target) => `第 ${target} 步有 ${issuesFor(target).length} 个问题`).join("；");
  });

  /* ---------------- 构建 ---------------- */
  function buildInput(): WizardBuildInput {
    return {
      ruleName: ruleName.value,
      universe: universe.value,
      universeMode: rolling.source.value,
      autoPolicy: rolling.validPolicy.value,
      trigger: trigger.value,
      context: contextTf.value,
      execution: execution.value,
      stages: stages.value,
    };
  }

  const built = computed(() => buildStrategyDraft(buildInput()));
  const chain = computed(() => strategyChain(buildInput()));
  /** 确认页/计划预览的自动跟踪文案（含条件摘要）。 */
  const autoPolicySummary = computed(() => (rolling.policy.value ? rollingPolicySummary(rolling.policy.value) : ""));
  const autoPlanPreview = computed(() => {
    const custom = creationMode.value === "custom";
    return rollingPlanPreviewText(rolling.policy.value, {
      evaluation: custom ? customEvaluation.value.join(" / ") || "未选择" : built.value.ruleTimeframes.join(" / "),
      execution: custom ? customExecution.value : execution.value,
      ruleCount: custom ? customRules.value.length : 1,
    });
  });

  const customPlan = computed(() =>
    buildCustomPlan({
      universe: universe.value,
      universeMode: rolling.source.value,
      autoPolicy: rolling.validPolicy.value,
      execution: customExecution.value,
      evaluation: customEvaluation.value,
      rules: customRules.value,
    }),
  );

  const universeText = computed(() => (universe.value.length ? universe.value.join("、") : "未选择"));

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
    if (pointer.startsWith("/name") || pointer.startsWith("/universe") || pointer.startsWith("/plan/universe")) {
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
    if (pointer.startsWith("/params") || pointer.startsWith("/code") || pointer.startsWith("/entrypoint") || pointer.startsWith("/plan/params")) {
      return 3;
    }
    return null;
  }

  /** 服务端 JSON Pointer → 就近字段锚点（能映射的才滚动，不猜未知路径）。 */
  function _pathField(path: string | null): string | null {
    if (!path) return null;
    const pointer = path.startsWith("/") ? path : `/${path}`;
    if (pointer.includes("/universe/window_trading_days")) return "window_trading_days";
    if (pointer.includes("/universe/min_avg_turnover_yuan")) return "min_avg_turnover_yuan";
    if (pointer.includes("/universe/eligibility_groups")) return "eligibility_groups";
    if (pointer === "/universe" || pointer === "/plan/universe") return isAutoUniverse.value ? "universe_source" : "universe";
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
    // 校验是全局动作：任一输入步骤有问题都先定位，不在第 3 步「假装通过」。
    if (issues.value.length) {
      showIssues.value = true;
      const first = issues.value[0];
      if (first) await gotoIssue(first);
      return;
    }
    checking.value = true;
    try {
      if (creationMode.value === "custom") {
        const result = await strategiesApi.planValidate(customPlan.value, "custom_code", buildEntrypoints(customRules.value));
        checkState.value = {
          ok: true,
          text: `执行计划校验通过（版本指纹 ${result.plan_hash.slice(0, 12)}）`,
          warnings: (result.warnings ?? []).map((item) => item.message ?? "").filter(Boolean),
        };
      } else if (!isTemplate.value) {
        const result = await strategiesApi.irValidate(built.value.plan, built.value.ir as unknown as Record<string, unknown>);
        checkState.value = {
          ok: true,
          text: `执行计划与规则校验通过（规则指纹 ${result.compiled_hash.slice(0, 12)}）`,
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
    if (isTemplate.value && isAutoUniverse.value) {
      submitError.value = ROLLING_TEMPLATE_AUTO_UNSUPPORTED_TEXT;
      await gotoIssue({ step: 1, field: "universe_source", message: ROLLING_TEMPLATE_AUTO_UNSUPPORTED_TEXT });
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
        const params = buildParamValues(templateFields.value, template.default_params, templateValues.value);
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
          universe: isAutoUniverse.value ? [] : universe.value,
        });
      }
      message.success("策略已创建，版本 1 已冻结");
      await router.push(`/strategies/${encodeURIComponent(created.strategy_id)}`);
    } catch (e) {
      submitError.value = _friendlyError(e);
      if (e instanceof StrategyApiError) {
        const rollingField = rolling.applyServerError(e);
        if (rollingField) {
          submitError.value = rolling.errors.value[rollingField] ?? "自动跟踪条件有误，请检查后重试。";
          await gotoIssue({ step: 1, field: ROLLING_FIELD_KEYS[rollingField], message: submitError.value });
          return;
        }
        if (isAutoUniverse.value && (Boolean(e.code?.startsWith("UNIVERSE_")) || (e.path ?? "").includes("/universe"))) {
          submitError.value = "自动跟踪条件无效，请检查后重试。";
          await gotoIssue({ step: 1, field: "universe_source", message: submitError.value });
          return;
        }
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

  return {
    router,
    step,
    creationMode,
    commonSource,
    name,
    submitting,
    submitError,
    showIssues,
    checking,
    checkState,
    rolling,
    isAutoUniverse,
    autoPolicySummary,
    autoPlanPreview,
    templateAutoBlocked,
    setUniverseSource,
    templateAutoUnsupportedText: ROLLING_TEMPLATE_AUTO_UNSUPPORTED_TEXT,
    liquidityNotice,
    instrumentTree,
    renderInstrumentLabel,
    instrumentsLoading,
    instrumentsError,
    universeKeys,
    loadInstruments,
    templatesLoading,
    templatesError,
    loadTemplates,
    selectedTemplate,
    isTemplate,
    commonOptions,
    PRESET_LIST,
    preset,
    ruleName,
    trigger,
    contextTf,
    execution,
    stages,
    triggerOptions,
    executionOptions,
    contextOptions,
    conditionTfOptions,
    presetDescription,
    customCode,
    customDefinitions,
    customValues,
    customExecution,
    customEvaluation,
    customRules,
    customSchema,
    customFields,
    templateFields,
    templateValues,
    onTemplateValue,
    onCustomValue,
    addCustomRule,
    updateCustomRule,
    removeCustomRule,
    issues,
    fieldMessages,
    stageFieldIssues,
    issueSummary,
    built,
    chain,
    universeText,
    gotoIssue,
    gotoStep,
    nextStep,
    prevStep,
    checkDraft,
    submit,
    PRESET_LABEL,
    STAGE_ACTION_LABEL,
    TIMEFRAME_LABEL,
    conditionText,
  };
}
