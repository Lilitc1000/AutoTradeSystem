<script setup lang="ts">
/** 新建回测弹窗：策略/品种树/日期/资金/风控/参数。
 *
 *  只走 props/emits，不接 store/API；品种树与流动性提示由传入 instruments 派生。
 *  回测固定使用策略最新版本（current_version），不提供历史版本选择。
 */

import { computed, h } from "vue";
import { NAlert, NButton, NDatePicker, NForm, NFormItem, NInput, NModal, NSelect, NSpace, NTag, NTreeSelect } from "naive-ui";
import type { SelectOption, TreeSelectOption } from "naive-ui";
import type { InstrumentItem, LiquidityMeta, RetailGrade } from "../../../api/market";
import type { StrategyBrief } from "../../../api/strategies";
import { buildInstrumentTree, buildLiquidityNotice, type InstrumentTreeNode } from "../../../lib/instrumentGroups";
import { ROLLING_BACKTEST_CREATE_HINT_1, ROLLING_BACKTEST_CREATE_HINT_2, rollingPolicySummary, type RollingUniversePolicy } from "../../../lib/rollingUniverse";
import type { ParamField } from "../../../lib/paramsSchema";
import type { BacktestCreateForm } from "../lib/create_form";
import { EXECUTION_INTERVAL_OPTIONS, ROLL_ADJUST_SELECT_OPTIONS, SIGNAL_INTERVAL_OPTIONS } from "../lib/create_form";
import BacktestParamFields from "./BacktestParamFields.vue";

const props = defineProps<{
  show: boolean;
  creating: boolean;
  error: string | null;
  form: BacktestCreateForm;
  strategyOptions: SelectOption[];
  createFields: ParamField[];
  strategies: StrategyBrief[];
  strategiesLoading: boolean;
  strategiesError: string | null;
  instruments: InstrumentItem[];
  instrumentsLoading: boolean;
  instrumentsError: string | null;
  liquidityMeta: LiquidityMeta | null;
  createDateError: string | null;
  autoMode: boolean;
  autoPolicy: RollingUniversePolicy | null;
  autoDateMissing: boolean;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  submit: [];
  "strategy-change": [value: string | number | null];
  "start-date-change": [value: string | [string, string] | null];
  "end-date-change": [value: string | [string, string] | null];
  "retry-instruments": [];
  "set-param": [key: string, value: unknown];
  "update:form": [form: BacktestCreateForm];
}>();

/** 受控表单更新：组件不直接改 prop，统一交给父 composable 落盘。 */
function patchForm(patch: Partial<BacktestCreateForm>) {
  emit("update:form", { ...props.form, ...patch });
}

const liquidityNotice = computed(() => buildLiquidityNotice(props.liquidityMeta));
const instrumentTree = computed<TreeSelectOption[]>(() => buildInstrumentTree(props.instruments) as unknown as TreeSelectOption[]);
const autoSummary = computed(() => (props.autoPolicy ? rollingPolicySummary(props.autoPolicy) : "按生效名单自动维护"));

/** 散户评级徽标配色：高=成功、中=警告、低=默认；UNKNOWN 不出徽标。 */
function gradeTagType(grade: RetailGrade): "success" | "warning" | "default" {
  if (grade === "HIGH") return "success";
  if (grade === "MEDIUM") return "warning";
  return "default";
}

/**
 * 品种树叶子渲染：分组标题原样；散户组叶子追加高/中/低徽标。
 * tooltip 用原生 `title`（中文原因），避免 n-tree-select 浮层被弹窗遮挡。
 */
function renderInstrumentLabel({ option }: { option: TreeSelectOption }) {
  const node = option as unknown as InstrumentTreeNode;
  const label = node.hint ? h("span", { title: node.hint }, node.label) : node.label;
  if (!node.grade || node.grade === "UNKNOWN") return label;
  return h("span", { class: "instrument-label" }, [
    label,
    h(NTag, { size: "tiny", bordered: false, type: gradeTagType(node.grade) }, { default: () => node.gradeLabel }),
  ]);
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="新建回测"
    style="width: 620px; max-width: 94vw"
    :content-style="{ maxHeight: 'calc(100vh - 220px)', overflowY: 'auto' }"
    data-testid="backtest-create-modal"
    :mask-closable="!creating"
    :close-on-esc="!creating"
    :closable="!creating"
    @update:show="emit('update:show', $event)"
  >
    <n-alert v-if="error" type="error" :bordered="false" class="page-alert" data-testid="backtest-create-error">
      {{ error }}
    </n-alert>
    <n-form label-placement="top" size="small" class="create-form">
      <n-form-item label="策略" required>
        <n-select
          :value="form.strategyId || null"
          :options="strategyOptions"
          :loading="strategiesLoading"
          placeholder="选择用户策略（默认策略在策略库中可编辑）"
          data-testid="backtest-strategy-select"
          @update:value="emit('strategy-change', $event)"
        />
      </n-form-item>
      <n-alert v-if="strategiesError" type="warning" :bordered="false" class="page-alert">{{ strategiesError }}</n-alert>
      <n-alert v-else-if="!strategiesLoading && strategies.length === 0" type="warning" :bordered="false" class="page-alert" data-testid="backtest-no-strategy">
        还没有可用的用户策略，请先到「策略库」新建策略（新用户的默认策略会出现在列表中）。
      </n-alert>

      <n-form-item v-if="autoMode" label="品种范围" required>
        <div class="auto-universe-card" data-testid="backtest-auto-universe">
          <div class="auto-universe-title">自动跟踪（{{ autoSummary }}）</div>
          <div class="field-hint">{{ ROLLING_BACKTEST_CREATE_HINT_1 }}</div>
          <div class="field-hint">{{ ROLLING_BACKTEST_CREATE_HINT_2 }}</div>
        </div>
      </n-form-item>
      <n-form-item v-else label="品种" required>
        <div class="field-block">
          <n-tree-select
            :value="form.symbolKeys"
            :options="instrumentTree"
            :render-label="renderInstrumentLabel"
            multiple
            checkable
            check-strategy="child"
            default-expand-all
            filterable
            :loading="instrumentsLoading"
            placeholder="按交易所门槛 / 散户可做分组选择品种"
            data-testid="backtest-instrument-select"
            style="width: 100%"
            @update:value="(value) => patchForm({ symbolKeys: value as string[] })"
          />
          <div v-if="instrumentsError" class="field-error">
            {{ instrumentsError }}
            <n-button size="tiny" tertiary @click="emit('retry-instruments')">重试</n-button>
          </div>
          <n-alert v-if="liquidityNotice" type="warning" :bordered="false" closable class="liquidity-notice" data-testid="backtest-liquidity-notice">
            {{ liquidityNotice }}
          </n-alert>
          <div v-if="!instrumentsError" class="field-hint">默认勾选常用评级；可手动选择全部品种。</div>
        </div>
      </n-form-item>

      <n-form-item label="信号周期" required>
        <n-select
          :value="form.signalIntervals"
          multiple
          :options="SIGNAL_INTERVAL_OPTIONS"
          placeholder="至少选择一个信号周期"
          @update:value="(value) => patchForm({ signalIntervals: value as string[] })"
        />
      </n-form-item>
      <n-form-item label="执行周期">
        <n-select
          :value="form.executionInterval"
          :options="EXECUTION_INTERVAL_OPTIONS"
          @update:value="(value) => patchForm({ executionInterval: String(value ?? '') })"
        />
      </n-form-item>

      <n-form-item label="复权方式">
        <div class="field-block">
          <n-select
            :value="form.rollAdjust"
            :options="ROLL_ADJUST_SELECT_OPTIONS"
            data-testid="backtest-roll-adjust"
            @update:value="(value) => patchForm({ rollAdjust: String(value ?? '') })"
          />
          <div class="field-hint">
            换月时调整历史价格：比例复权保持收益率连续（默认），价差复权保持点数差，不复权使用原始价格。 规则策略暂未接入后复权，实际口径以报告为准。
          </div>
        </div>
      </n-form-item>

      <n-form-item :label="autoMode ? '回测区间（必填）' : '回测区间（可选）'" :required="autoMode">
        <div class="field-block">
          <div class="date-range">
            <n-date-picker
              :formatted-value="form.startDate"
              type="date"
              value-format="yyyy-MM-dd"
              placeholder="开始日期"
              clearable
              style="width: 100%"
              data-testid="backtest-start-date"
              @update:formatted-value="emit('start-date-change', $event)"
            />
            <span class="date-sep">至</span>
            <n-date-picker
              :formatted-value="form.endDate"
              type="date"
              value-format="yyyy-MM-dd"
              placeholder="结束日期"
              clearable
              style="width: 100%"
              data-testid="backtest-end-date"
              @update:formatted-value="emit('end-date-change', $event)"
            />
          </div>
          <div v-if="createDateError" class="field-error" data-testid="backtest-date-error">
            {{ createDateError }}
          </div>
          <div v-else-if="autoMode && autoDateMissing" class="field-error" data-testid="backtest-auto-date-hint">请选择回测起止日期。</div>
          <div v-else-if="autoMode" class="field-hint">自动跟踪回测必须填写起止日期；按自然日含起止，格式 YYYY-MM-DD。</div>
          <div v-else class="field-hint">不填则回测全部历史；按自然日含起止，格式 YYYY-MM-DD。</div>
        </div>
      </n-form-item>

      <n-form-item label="初始资金" required>
        <n-input :value="form.capital" placeholder="1000000" @update:value="(value) => patchForm({ capital: value })" />
      </n-form-item>
      <n-form-item label="单笔风险比例" required>
        <div class="field-block">
          <n-input :value="form.riskPct" placeholder="0.01" data-testid="backtest-risk-pct" @update:value="(value) => patchForm({ riskPct: value })" />
          <div class="field-hint">每笔交易允许亏损的账户权益占比，取值 0~1（如 0.01 = 1%）。</div>
        </div>
      </n-form-item>
      <n-form-item label="止损倍数" required>
        <div class="field-block">
          <n-input
            :value="form.stopMultiplier"
            placeholder="2"
            data-testid="backtest-stop-multiplier"
            @update:value="(value) => patchForm({ stopMultiplier: value })"
          />
          <div class="field-hint">止损距离 = ATR × 倍数，倍数越大止损越宽松。</div>
        </div>
      </n-form-item>

      <div class="section-label param-title">策略参数（按版本参数定义）</div>
      <BacktestParamFields :fields="createFields" :values="form.paramValues" @set-param="(key, value) => emit('set-param', key, value)" />
    </n-form>
    <template #footer>
      <n-space justify="end">
        <n-button size="small" :disabled="creating" @click="emit('update:show', false)">取消</n-button>
        <n-button
          size="small"
          type="primary"
          :loading="creating"
          :disabled="!form.strategyId || strategiesLoading || autoDateMissing"
          data-testid="backtest-create-submit"
          @click="emit('submit')"
        >
          提交回测
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style scoped>
.page-alert {
  margin-bottom: 10px;
}
.section-label {
  font-size: 12px;
  color: var(--text-secondary);
}
.create-form .param-title {
  margin: 6px 0 4px;
}
.date-range {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: 8px;
}
.date-sep {
  font-size: 12px;
  color: var(--text-tertiary);
}
.field-hint {
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-tertiary);
}
.liquidity-notice {
  margin-top: 6px;
}
.instrument-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.field-block {
  width: 100%;
}
.field-error {
  margin-top: 4px;
  font-size: 11px;
  color: var(--danger, #f0304a);
  display: flex;
  align-items: center;
  gap: 8px;
}
.auto-universe-card {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.auto-universe-title {
  font-size: 12px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--text-primary);
  word-break: break-word;
}
</style>
