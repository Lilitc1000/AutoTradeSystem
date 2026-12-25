<script setup lang="ts">
/** 新建策略向导 `/strategies/new`：全页三步，替代旧 820px 弹窗。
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
 *  - 校验阻断项与既有规则一致：执行只 `next_open`、无 TTL、末阶段不开仓、
 *    中间阶段不平仓、未声明不伪造。
 *
 *  页面壳只保留步骤布局；状态/校验/提交在 `composables/useStrategyWizard`。
 */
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
  NTreeSelect,
} from "naive-ui";
import CodeEditor from "./components/CodeEditor.vue";
import ParamSchemaEditor from "./components/ParamSchemaEditor.vue";
import StageChainEditor from "./components/StageChainEditor.vue";
import StrategyAutoUniverseConfirm from "./components/StrategyAutoUniverseConfirm.vue";
import StrategyAutoUniversePanel from "./components/StrategyAutoUniversePanel.vue";
import StrategyParamForm from "./components/StrategyParamForm.vue";
import { ROLLING_CODE_NOTE } from "../../lib/rollingUniverse";
import { useStrategyWizard } from "./composables/useStrategyWizard";

const {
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
  templateAutoUnsupportedText,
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
  templateValues,
  customExecution,
  customEvaluation,
  customRules,
  customFields,
  templateFields,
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
  nextStep,
  prevStep,
  checkDraft,
  submit,
  PRESET_LABEL,
  STAGE_ACTION_LABEL,
  TIMEFRAME_LABEL,
  conditionText,
} = useStrategyWizard();

function onSourceChange(value: string | number | null): void {
  if (value === "manual" || value === "auto") setUniverseSource(value);
}
</script>

<template>
  <div class="wizard">
    <div class="page-head">
      <div class="head-left">
        <n-button size="small" quaternary :disabled="submitting" data-testid="wizard-back" @click="router.push('/strategies')"> ← 策略库 </n-button>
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

    <n-alert v-if="showIssues && issues.length" type="warning" :bordered="false" class="page-alert" data-testid="wizard-issue-summary">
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

    <n-alert v-if="submitError" type="error" :bordered="false" class="page-alert" data-testid="wizard-submit-error">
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
                <n-select v-model:value="commonSource" :options="commonOptions" :loading="templatesLoading" data-testid="wizard-common-source" />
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
                {{ selectedTemplate?.description || "模板策略由服务端内置规则与执行计划。" }}
              </div>
              <n-alert v-if="isTemplate" type="info" :bordered="false" class="page-alert">
                模板策略由系统自动生成执行计划与代码入口（代码策略），无需在此填写规则或执行计划。
              </n-alert>
            </template>
            <div v-else class="mode-hint">自定义策略使用代码编辑器编辑代码，并必须填写执行计划元数据；不提供规则/条件/状态机表单。</div>

            <n-form-item label="策略名称" required :data-issue-field="'name'">
              <n-input v-model:value="name" maxlength="40" show-count placeholder="例如：15m 趋势 + 60m 过滤" data-testid="wizard-name" />
              <div v-for="(message, index) in fieldMessages('name')" :key="index" class="field-error">
                {{ message }}
              </div>
            </n-form-item>

            <n-form-item label="品种来源" required>
              <div class="field-block" data-issue-field="universe_source">
                <n-radio-group :value="rolling.source.value" size="small" data-testid="wizard-universe-source" @update:value="onSourceChange">
                  <n-radio-button value="manual">手动选择</n-radio-button>
                  <n-radio-button value="auto">自动跟踪</n-radio-button>
                </n-radio-group>
                <div class="field-hint">已选手动品种会保留；切回「手动选择」可继续使用。</div>
                <n-alert v-if="templateAutoBlocked" type="warning" :bordered="false" class="liquidity-notice" data-testid="wizard-template-auto-unsupported">
                  {{ templateAutoUnsupportedText }}
                </n-alert>
              </div>
            </n-form-item>

            <n-form-item v-if="!isAutoUniverse" label="品种" required>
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
                <div class="field-hint">默认勾选常用评级，可手动调整。</div>
                <div v-for="(message, index) in fieldMessages('universe')" :key="index" class="field-error">
                  {{ message }}
                </div>
              </div>
            </n-form-item>
            <strategy-auto-universe-panel
              v-else
              :fields="rolling.fields"
              :errors="rolling.errors.value"
              :preview="rolling.preview.value"
              :preview-loading="rolling.previewLoading.value"
              :preview-error="rolling.previewError.value"
              :preview-dirty="rolling.previewDirty.value"
              :preview-expired="rolling.previewExpired.value"
              @update:groups="rolling.setEligibilityGroups"
              @update:window="rolling.setWindowTradingDays"
              @update:turnover="rolling.setMinTurnoverYi"
              @refresh-preview="rolling.refreshPreview"
            />
          </n-form>
        </div>

        <!-- ② 规则与阶段 -->
        <div v-else-if="step === 2" class="step-body">
          <template v-if="isTemplate">
            <n-alert type="info" :bordered="false" class="page-alert"> 模板策略已内置规则与执行方式，本页不编辑阶段链；参数在下一步填写。 </n-alert>
            <div class="rule-grid">
              <div class="rule-item">
                <span class="rule-label">模板</span><span>{{ selectedTemplate?.name }}</span>
              </div>
              <div class="rule-item">
                <span class="rule-label">说明</span><span>{{ selectedTemplate?.description || "—" }}</span>
              </div>
              <div class="rule-item">
                <span class="rule-label">{{ isAutoUniverse ? "品种来源" : "品种" }}</span>
                <span>{{ isAutoUniverse ? "自动跟踪" : universeText }}</span>
              </div>
              <div v-if="isAutoUniverse" class="rule-item">
                <span class="rule-label">跟踪条件</span><span>{{ autoPolicySummary }}</span>
              </div>
            </div>
          </template>

          <template v-else-if="creationMode === 'custom'">
            <div class="rule-grid">
              <label class="rule-item" data-issue-field="evaluation">
                <span class="rule-label">评估周期（可多选）</span>
                <n-select v-model:value="customEvaluation" :options="triggerOptions" multiple size="small" data-testid="wizard-custom-evaluation" />
              </label>
              <label class="rule-item" data-issue-field="execution">
                <span class="rule-label">执行周期</span>
                <n-select v-model:value="customExecution" :options="executionOptions" size="small" data-testid="wizard-custom-execution" />
              </label>
            </div>
            <n-alert type="info" :bordered="false" class="page-alert">
              执行计划是只读的执行元数据（规则 id / 名称 / 摘要 / 执行周期），不参与执行；规则 id 必须与代码入口一一对应。
            </n-alert>

            <div class="custom-rules">
              <div class="rules-head">
                <span class="section-label">执行计划规则</span>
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
                <n-input :value="rule.name" size="small" placeholder="规则名称" @update:value="(value: string) => updateCustomRule(index, { name: value })" />
                <n-input
                  :value="rule.entrypoint"
                  size="small"
                  placeholder="代码入口类名"
                  class="entry-input"
                  @update:value="(value: string) => updateCustomRule(index, { entrypoint: value })"
                />
                <n-button size="tiny" text type="error" :disabled="customRules.length <= 1" @click="removeCustomRule(index)"> 移除 </n-button>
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

            <div class="fixed-hint">信号在评估周期 K 线收盘时产生；订单在下一根执行周期开盘执行。</div>
            <n-divider />
            <div class="section-label" data-issue-field="code">策略代码</div>
            <code-editor v-model="customCode" height="400px" />
            <div v-for="(message, index) in fieldMessages('code')" :key="index" class="field-error">
              {{ message }}
            </div>
            <div class="field-hint code-hint">
              建议在关键节点调用 <code>ctx.set_phase("阶段名")</code> 与 <code>ctx.set_reason("原因")</code>；
              未声明阶段时，监控页显示「未声明」，不展示时间线。策略动作统一进入风控校验。
            </div>
            <div v-if="isAutoUniverse" class="field-hint code-hint" data-testid="wizard-code-auto-hint">{{ ROLLING_CODE_NOTE }}</div>
            <div class="condition-block" data-issue-field="params">
              <div class="section-label">参数定义</div>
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
                <n-input v-model:value="ruleName" size="small" maxlength="40" data-testid="wizard-rule-name" />
                <span v-for="(message, index) in fieldMessages('ruleName')" :key="index" class="field-error">{{ message }}</span>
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
                <span v-for="(message, index) in fieldMessages('context')" :key="index" class="field-error">{{ message }}</span>
              </label>
              <label class="rule-item" data-issue-field="trigger">
                <span class="rule-label">触发周期（必填）</span>
                <n-select v-model:value="trigger" :options="triggerOptions" size="small" data-testid="wizard-trigger" />
                <span v-for="(message, index) in fieldMessages('trigger')" :key="index" class="field-error">{{ message }}</span>
              </label>
              <label class="rule-item" data-issue-field="execution">
                <span class="rule-label">执行周期（必填）</span>
                <n-select v-model:value="execution" :options="executionOptions" size="small" data-testid="wizard-execution" />
                <span v-for="(message, index) in fieldMessages('execution')" :key="index" class="field-error">{{ message }}</span>
              </label>
            </div>
            <div class="fixed-hint">信号在触发周期 K 线收盘时产生；订单在下一根执行周期开盘执行。</div>

            <div class="execution-banner">
              <span class="banner-dot" />
              执行时点：{{ TIMEFRAME_LABEL[execution] }} 下一根开盘；不设等待根数。
            </div>

            <stage-chain-editor v-model="stages" :multi="preset === 'multi' || stages.length > 1" :tf-options="conditionTfOptions" :issues="stageFieldIssues" />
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
              <template v-if="isAutoUniverse">{{ autoPlanPreview }}</template>
              <template v-else-if="creationMode === 'custom'">
                执行计划 · 自定义代码 · 品种 {{ universeText }} · 评估 {{ customEvaluation.join(" / ") || "未选择" }} → 执行 {{ customExecution }} · 规则
                {{ customRules.length }} 条
              </template>
              <template v-else>
                执行计划 · 表单生成 · 品种 {{ universeText }} · 评估 {{ built.ruleTimeframes.join(" / ") }} → 执行 {{ execution }} · 规则 1 条
              </template>
            </div>
          </div>

          <div class="rule-grid confirm-grid">
            <div class="rule-item">
              <span class="rule-label">策略名称</span><span>{{ name || "未填写" }}</span>
            </div>
            <div class="rule-item">
              <span class="rule-label">{{ isAutoUniverse ? "品种来源" : "品种" }}</span>
              <span v-if="isAutoUniverse">自动跟踪</span>
              <span v-else class="num">{{ universeText }}</span>
            </div>
            <strategy-auto-universe-confirm
              v-if="isAutoUniverse"
              :policy="rolling.policy.value"
              :preview="rolling.preview.value"
              :loading="rolling.previewLoading.value"
              :error="rolling.previewError.value"
              :dirty="rolling.previewDirty.value"
            />
            <div class="rule-item">
              <span class="rule-label">规则摘要</span>
              <span v-if="isTemplate">{{ selectedTemplate?.description || "模板内置" }}</span>
              <span v-else-if="creationMode === 'custom'">{{ customRules.length }} 条执行计划规则</span>
              <span v-else>
                {{ ruleName }} ·
                {{ stages.map((stage) => `${stage.name}（${STAGE_ACTION_LABEL[stage.action]}）`).join(" → ") }}
              </span>
            </div>
            <div class="rule-item">
              <span class="rule-label">执行方式</span>
              <span v-if="!isTemplate">
                {{ TIMEFRAME_LABEL[creationMode === "custom" ? customExecution : execution] }}
                下一根开盘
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
            <strategy-param-form v-if="templateFields.length" :fields="templateFields" :values="templateValues" @change="onTemplateValue" />
            <div v-else class="param-empty">该模板无需填写参数。</div>
          </template>

          <template v-if="creationMode === 'custom'">
            <div class="section-label param-title">代码摘要</div>
            <div class="code-summary num">{{ customCode.split("\n").length }} 行 · 入口 {{ customRules.length }} 个 · 参数 {{ customFields.length }} 个</div>
            <div class="section-label param-title">执行计划元数据</div>
            <div v-for="rule in customRules" :key="rule.id" class="plan-row num">
              <span>{{ rule.id }}</span>
              <span>{{ rule.name }}</span>
              <span>{{ rule.entrypoint }}</span>
            </div>
            <div class="section-label param-title">参数值（只显示显示名称）</div>
            <strategy-param-form v-if="customFields.length" :fields="customFields" :values="customValues" @change="onCustomValue" />
            <div v-else class="param-empty">尚未添加参数。</div>
          </template>

          <n-divider />
          <div class="check-row">
            <n-button size="small" :loading="checking" data-testid="wizard-check" @click="checkDraft"> 校验 </n-button>
            <span v-if="checkState" class="check-text" :class="checkState.ok ? 'text-ok' : 'text-error'">
              {{ checkState.text }}
            </span>
          </div>
          <n-alert v-if="checkState && checkState.warnings.length" type="info" :bordered="false" class="page-alert">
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
          <n-button v-if="step < 3" size="small" type="primary" data-testid="wizard-next" @click="nextStep"> 下一步 </n-button>
          <n-button v-else size="small" type="primary" :loading="submitting" data-testid="wizard-submit" @click="submit"> 创建策略 </n-button>
        </n-space>
      </n-space>
    </div>
  </div>
</template>

<style scoped src="./strategy_wizard.css"></style>
