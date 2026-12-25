<script setup lang="ts">
/** 自动跟踪条件表单：准入分组、统计窗口、日均成交额门槛。
 *
 *  受控组件：值/错误由父级草稿传入，只通过 emit 回写；不直接调用 API。
 *  选项顺序沿用现有分组（50 万门槛 / 10 万门槛 / 散户可做）；默认仅散户可做；
 *  选中门槛组时加重权限提示（自动跟踪不校验账号交易权限）。
 */
import { computed } from "vue";
import { NAlert, NCheckbox, NCheckboxGroup, NInput } from "naive-ui";
import {
  ROLLING_CONDITION_HINT,
  ROLLING_GROUP_LABELS,
  ROLLING_GROUP_UI_ORDER,
  ROLLING_PERMISSION_GATE_NOTE,
  ROLLING_PERMISSION_PREFIX,
  normalizeRollingGroups,
  policyIncludesGate,
  type RollingUniverseFieldErrors,
  type RollingUniverseGroup,
} from "../lib/rollingUniverse";

const props = defineProps<{
  eligibilityGroups: string[];
  windowTradingDays: string;
  minTurnoverYi: string;
  errors?: Partial<RollingUniverseFieldErrors> | null;
}>();

const emit = defineEmits<{
  "update:eligibilityGroups": [value: string[]];
  "update:windowTradingDays": [value: string];
  "update:minTurnoverYi": [value: string];
}>();

const selectedGroups = computed(() => normalizeRollingGroups(props.eligibilityGroups));
const hasGate = computed(() => policyIncludesGate({ eligibility_groups: selectedGroups.value }));
const windowHint = computed(() => {
  const text = props.windowTradingDays.trim();
  const label = /^\d+$/.test(text) ? text : "N";
  return `按连续交易日计算；窗口内不足 ${label} 个交易日或存在行情缺失的品种不纳入。`;
});
const windowDescribedBy = computed(() =>
  ["rolling-window-days-hint", props.errors?.windowTradingDays ? "rolling-window-days-error" : ""].filter(Boolean).join(" "),
);
const thresholdDescribedBy = computed(() => ["rolling-threshold-hint", props.errors?.minTurnoverYi ? "rolling-threshold-error" : ""].filter(Boolean).join(" "));
const groupsDescribedBy = computed(() =>
  ["rolling-groups-hint", "rolling-permission-note", props.errors?.eligibilityGroups ? "rolling-groups-error" : ""].filter(Boolean).join(" "),
);

function onGroupsChange(value: Array<string | number> | null): void {
  const allowed = value ?? [];
  emit(
    "update:eligibilityGroups",
    allowed.map(String).filter((item): item is RollingUniverseGroup => (ROLLING_GROUP_UI_ORDER as readonly string[]).includes(item)),
  );
}
</script>

<template>
  <section class="ru-fields" data-testid="rolling-universe-fields" aria-labelledby="rolling-fields-title">
    <div id="rolling-fields-title" class="ru-title">自动跟踪条件</div>

    <fieldset class="ru-fieldset" data-issue-field="eligibility_groups">
      <legend class="ru-label">准入分组<span class="ru-required" aria-hidden="true">*</span></legend>
      <div data-testid="rolling-eligibility-groups" :aria-describedby="groupsDescribedBy">
        <n-checkbox-group :value="selectedGroups" @update:value="onGroupsChange">
          <div class="ru-groups">
            <n-checkbox
              v-for="group in ROLLING_GROUP_UI_ORDER"
              :key="group"
              :value="group"
              :label="ROLLING_GROUP_LABELS[group]"
              :data-testid="`rolling-group-${group}`"
            />
          </div>
        </n-checkbox-group>
        <div id="rolling-groups-hint" class="ru-hint">{{ ROLLING_CONDITION_HINT }}</div>
        <n-alert
          id="rolling-permission-note"
          :type="hasGate ? 'warning' : 'info'"
          :bordered="false"
          class="ru-permission"
          :data-testid="hasGate ? 'rolling-gate-warning' : 'rolling-permission-note'"
        >
          <template v-if="hasGate">{{ ROLLING_PERMISSION_PREFIX }}{{ ROLLING_PERMISSION_GATE_NOTE }}</template>
          <template v-else>{{ ROLLING_PERMISSION_PREFIX }}</template>
        </n-alert>
        <div v-if="props.errors?.eligibilityGroups" id="rolling-groups-error" class="ru-error" role="alert" data-testid="rolling-groups-error">
          {{ props.errors.eligibilityGroups }}
        </div>
      </div>
    </fieldset>

    <div class="ru-field" data-issue-field="window_trading_days">
      <label class="ru-label" for="rolling-window-days-input">统计窗口<span class="ru-required" aria-hidden="true">*</span></label>
      <n-input
        :value="props.windowTradingDays"
        placeholder="20"
        data-testid="rolling-window-days"
        :input-props="{ id: 'rolling-window-days-input', inputmode: 'numeric', 'aria-describedby': windowDescribedBy }"
        @update:value="(value: string) => emit('update:windowTradingDays', value)"
      >
        <template #suffix>个交易日</template>
      </n-input>
      <div id="rolling-window-days-hint" class="ru-hint">{{ windowHint }}</div>
      <div v-if="props.errors?.windowTradingDays" id="rolling-window-days-error" class="ru-error" role="alert" data-testid="rolling-window-error">
        {{ props.errors.windowTradingDays }}
      </div>
    </div>

    <div class="ru-field" data-issue-field="min_avg_turnover_yuan">
      <label class="ru-label" for="rolling-min-turnover-input">日均成交额门槛<span class="ru-required" aria-hidden="true">*</span></label>
      <n-input
        :value="props.minTurnoverYi"
        placeholder="20"
        data-testid="rolling-min-turnover-yi"
        :input-props="{ id: 'rolling-min-turnover-input', inputmode: 'decimal', 'aria-describedby': thresholdDescribedBy }"
        @update:value="(value: string) => emit('update:minTurnoverYi', value)"
      >
        <template #suffix>亿元</template>
      </n-input>
      <div id="rolling-threshold-hint" class="ru-hint">按每个交易日收盘价 × 成交量 × 合约乘数计算，窗口内取日均值；不低于门槛才纳入。</div>
      <div v-if="props.errors?.minTurnoverYi" id="rolling-threshold-error" class="ru-error" role="alert" data-testid="rolling-threshold-error">
        {{ props.errors.minTurnoverYi }}
      </div>
    </div>
  </section>
</template>

<style scoped>
.ru-fields {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
  min-width: 0;
}
.ru-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.ru-fieldset,
.ru-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  border: 0;
  min-width: 0;
}
.ru-label {
  padding: 0;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}
.ru-required {
  margin-left: 2px;
  color: var(--error);
}
.ru-groups {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
}
.ru-hint {
  font-size: 11px;
  line-height: 1.6;
  color: var(--text-tertiary);
  word-break: break-word;
}
.ru-permission {
  margin-top: 2px;
}
.ru-error {
  font-size: 11px;
  line-height: 1.5;
  color: var(--error);
}
@media (max-width: 760px) {
  .ru-fields {
    padding: 10px 12px;
  }
  .ru-groups {
    gap: 6px 10px;
  }
}
</style>
