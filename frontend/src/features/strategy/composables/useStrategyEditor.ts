/** 策略编辑器：版本草稿、参数表单、风控表单与保存新版本。
 *
 *  依赖方向：editor → dryRun（作废/展示失败）与 data（applyDetail）通过注入，
 *  不允许 dryRun 反向 import editor；payload 构造统一走 `lib/detail_form`。
 */

import { computed, reactive, ref, type ComputedRef, type Ref } from "vue";
import type { MessageApi } from "naive-ui";
import { StrategyApiError, strategiesApi } from "../../../api/strategies";
import type { StrategyDetail, StrategyVersion, StrategyVersionPayload } from "../../../api/strategies";
import { buildParamFields, validateParamField } from "../../../lib/paramsSchema";
import {
  operationErrorMessage,
  isDryRunFailure,
} from "../../../lib/strategy_dry_run";
import {
  riskConfigErrorText,
  riskFormFromLimits,
  riskFormFromParams,
  type RiskFormValue,
} from "../../../lib/risk_limits";
import {
  buildVersionPayload as buildVersionPayloadFromState,
  type StrategyBusyState,
  type StrategyEditorTab,
} from "../lib/detail_form";

export interface StrategyEditorOptions {
  detail: Ref<StrategyDetail | null>;
  selected: ComputedRef<StrategyVersion | null>;
  currentVersion: ComputedRef<number | null>;
  riskEditable: ComputedRef<boolean>;
  canModifyVersion: ComputedRef<boolean>;
  legacy: ComputedRef<boolean>;
  busy: Ref<StrategyBusyState>;
  message: MessageApi;
  dryRun: {
    invalidateDryRun: () => void;
    showMutationDryRunFailure: (error: unknown) => void;
    clearDryRunResult: () => void;
  };
  applyDetail: (detail: StrategyDetail, preferred?: number | null) => void;
}

export function useStrategyEditor(options: StrategyEditorOptions) {
  const editor = reactive({
    code: "",
    changelog: "",
    paramValues: {} as Record<string, unknown>,
  });
  const riskForm = ref<RiskFormValue>(riskFormFromParams(null));
  const formError = ref<string | null>(null);
  const riskError = ref<string | null>(null);
  const editorTab = ref<StrategyEditorTab>("rules");

  const schemaObject = computed<Record<string, unknown>>(
    () => options.selected.value?.params_schema ?? {},
  );
  const paramFields = computed(() => buildParamFields(schemaObject.value));

  /** 表单值 = 版本 params 基底 + 用户编辑覆盖（含 schema 默认值）。
   *  不能复用 `buildParamValues`：它把空字符串当成“未填”回退基值，用户清空文本后
   *  无法看到空值/内联错误；提交值与显示值必须一致。 */
  const paramFormValues = computed<Record<string, unknown>>(() => {
    const out: Record<string, unknown> = { ...(options.selected.value?.params ?? {}) };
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
    options.dryRun.invalidateDryRun();
    const version = options.selected.value;
    formError.value = null;
    riskError.value = null;
    options.dryRun.clearDryRunResult();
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
    const isCurrent = version.version === options.currentVersion.value;
    riskForm.value =
      isCurrent && options.detail.value?.risk_limits
        ? riskFormFromLimits(options.detail.value.risk_limits)
        : riskFormFromParams(version.params);
  }

  function setFieldValue(key: string, value: unknown) {
    editor.paramValues = { ...editor.paramValues, [key]: value };
    paramTouched.value = new Set(paramTouched.value).add(key);
  }

  function onRiskUpdate(value: RiskFormValue) {
    riskForm.value = value;
    riskError.value = null;
  }

  function getPayload(): StrategyVersionPayload | null {
    const result = buildVersionPayloadFromState({
      detail: options.detail.value,
      version: options.selected.value,
      currentVersion: options.currentVersion.value,
      paramFormValues: paramFormValues.value,
      paramAllErrors: paramAllErrors.value,
      riskForm: riskForm.value,
      riskEditable: options.riskEditable.value,
      editorCode: editor.code,
      editorChangelog: editor.changelog,
      schemaObject: schemaObject.value,
    });
    if (result.ok) {
      formError.value = null;
      riskError.value = null;
      return result.payload;
    }
    if (result.submitAttempted) {
      paramSubmitAttempted.value = true;
      // 字段级阶段会先清空旧错误，再落具体错误（与拆分前一致）。
      formError.value = null;
      riskError.value = null;
    }
    formError.value = result.message;
    if (result.riskError !== undefined) riskError.value = result.riskError;
    if (result.tab) editorTab.value = result.tab;
    return null;
  }

  async function saveVersion() {
    if (!options.detail.value || !options.selected.value || options.busy.value) return;
    if (!options.canModifyVersion.value) {
      options.message.warning(
        options.legacy.value
          ? "历史策略只读，不能保存新版本"
          : "运行中实例存在，请先停止实例再保存新版本",
      );
      return;
    }
    const payload = getPayload();
    if (!payload) return;

    options.busy.value = "save";
    try {
      const next = await strategiesApi.addVersion(options.detail.value.strategy_id, payload);
      options.applyDetail(next, next.current_version ?? null);
      options.message.success("新版本已保存，并设为当前版本");
      // 保存成功即代表该快照已通过后端门禁；清掉旧检查明细，避免对应到过期草稿。
      options.dryRun.clearDryRunResult();
    } catch (e) {
      if (e instanceof StrategyApiError && e.code === "RISK_CONFIG_INVALID") {
        riskError.value =
          riskConfigErrorText(e.code) ?? operationErrorMessage(e, "风控配置不合法");
      } else {
        formError.value = operationErrorMessage(e, "保存失败，请稍后重试。");
        options.dryRun.showMutationDryRunFailure(e);
        // 运行检查失败通常指向源码/沙箱；不要一律跳到参数页。
        if (!isDryRunFailure(e)) editorTab.value = "params";
      }
    } finally {
      options.busy.value = "";
    }
  }

  return {
    editor,
    riskForm,
    formError,
    riskError,
    editorTab,
    schemaObject,
    paramFields,
    paramFormValues,
    paramTouched,
    paramSubmitAttempted,
    paramAllErrors,
    paramVisibleErrors,
    loadEditor,
    setFieldValue,
    onRiskUpdate,
    getPayload,
    saveVersion,
  };
}
