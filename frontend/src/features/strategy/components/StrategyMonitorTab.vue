<script setup lang="ts">
/** 策略详情「实例监控」tab：实例行（启停/日志/换月联动/账号绑定/冻结风控）+ 实时状态面板。
 *
 *  不 import store/API：滚月计划通过 props 回调注入，账号绑定用纯函数。
 */
import { computed } from "vue";
import { NButton, NDivider, NEmpty, NSpace, NTag } from "naive-ui";
import type { TradeAccountView } from "../../../api/accounts";
import type { RollPlanView } from "../../../api/rolls";
import type { InstanceUniverseResponse, StrategyDetail, StrategyInstance } from "../../../api/strategies";
import { buildInstanceUniverseView, instanceRowSummaryText, policyForVersion } from "../../../lib/instanceUniverse";
import type { RollingUniversePolicy } from "../../../lib/rollingUniverse";
import { humanizePendingText, strategyInstanceStatusLabel } from "../../../lib/status_text";
import { rollsPath } from "../../../lib/roll_marks";
import { boundAccountDisplay } from "../../../lib/strategyBinding";
import { isActiveInstanceStatus } from "../../../lib/strategy_display";
import RollPlanTag from "../../../components/RollPlanTag.vue";
import InstanceStatePanel from "./InstanceStatePanel.vue";
import { frozenRiskText, fmtTime, statusType, subscriptionsText } from "../lib/detail_display";

const props = defineProps<{
  detail: StrategyDetail;
  strategyInstances: StrategyInstance[];
  accounts: TradeAccountView[];
  executionText: string;
  busyInstance: string | null;
  busy: string;
  legacy: boolean;
  universes?: Record<string, InstanceUniverseResponse>;
  universeLoading?: Record<string, boolean>;
  universeErrors?: Record<string, string | null>;
  rollPlanOf: (inst: StrategyInstance) => RollPlanView | null;
}>();

const emit = defineEmits<{
  toggle: [inst: StrategyInstance];
  start: [inst: StrategyInstance];
  stop: [inst: StrategyInstance];
  logs: [inst: StrategyInstance];
  "refresh-universe": [instanceId: string];
}>();

const autoPolicy = computed<RollingUniversePolicy | null>(() => policyForVersion(props.detail));

function universeSummary(inst: StrategyInstance): string {
  if (inst.universe_mode !== "auto_turnover") return subscriptionsText(inst);
  const view = props.universes?.[inst.instance_id];
  return instanceRowSummaryText(view ? buildInstanceUniverseView(view, autoPolicy.value) : null);
}

function planOf(inst: StrategyInstance): RollPlanView | null {
  return props.rollPlanOf(inst);
}

function binding(inst: StrategyInstance) {
  return boundAccountDisplay(inst, props.accounts);
}
</script>

<template>
  <div class="instance-head">
    <span class="section-label">共 {{ props.strategyInstances.length }} 个实例</span>
    <span class="section-hint">启停与日志见右栏/实例行</span>
  </div>
  <n-empty v-if="props.strategyInstances.length === 0" description="还没有运行实例" />
  <div v-for="inst in props.strategyInstances" :key="inst.instance_id" class="instance-row">
    <div class="instance-main">
      <div class="instance-title">
        <span class="num">{{ inst.instance_id }}</span>
        <n-tag size="small" :bordered="false" :type="statusType(inst.status)">
          {{ strategyInstanceStatusLabel(inst.status) }}
        </n-tag>
        <RollPlanTag v-if="planOf(inst)" kind="ROLLING" label="换月中" :plan-id="planOf(inst)!.plan_id" test-id="instance-rolling-tag" />
        <router-link v-if="planOf(inst)" :to="rollsPath(planOf(inst)!.plan_id)" class="instance-roll-link" data-testid="instance-roll-link">
          最近移仓计划
        </router-link>
        <n-tag v-if="binding(inst).environment" size="small" :bordered="false" :type="binding(inst).tagType" data-testid="instance-env-tag">
          {{ binding(inst).environmentLabel }}
        </n-tag>
        <span class="instance-binding" :class="{ 'instance-binding-empty': !binding(inst).bound }" data-testid="instance-binding">
          {{ binding(inst).bound ? `绑定 ${binding(inst).label}` : "未绑定账号" }}
        </span>
      </div>
      <div class="instance-meta">
        <span>v{{ inst.param_version }}</span>
        <span :data-testid="inst.universe_mode === 'auto_turnover' ? 'instance-universe-summary' : undefined">{{ universeSummary(inst) }}</span>
        <span class="num">资金 {{ inst.capital_slice }}</span>
        <span class="num">{{ frozenRiskText(inst) }}</span>
        <span>最近 K 线 {{ fmtTime(inst.last_bar_ts) }}</span>
      </div>
      <div v-if="inst.last_error" class="instance-error">
        {{ humanizePendingText(inst.last_error) }}
      </div>
    </div>
    <n-space>
      <n-button size="tiny" @click="emit('logs', inst)">日志</n-button>
      <n-button
        size="tiny"
        :type="isActiveInstanceStatus(inst.status) ? 'error' : 'primary'"
        :loading="props.busyInstance === inst.instance_id"
        :disabled="props.busyInstance !== null || props.busy !== '' || (props.legacy && !isActiveInstanceStatus(inst.status))"
        :title="
          props.legacy && !isActiveInstanceStatus(inst.status)
            ? '历史策略需迁移后运行'
            : props.busyInstance !== null || props.busy !== ''
              ? '正在处理其他操作，请稍候'
              : undefined
        "
        @click="emit('toggle', inst)"
      >
        {{ isActiveInstanceStatus(inst.status) ? "停止" : "启动" }}
      </n-button>
    </n-space>
  </div>
  <n-divider />
  <instance-state-panel
    :strategy-id="props.detail.strategy_id"
    :instances="props.strategyInstances"
    :accounts="props.accounts"
    :execution-text="props.executionText"
    :universes="props.universes"
    :universe-loading="props.universeLoading"
    :universe-errors="props.universeErrors"
    :universe-policy="autoPolicy"
    @start="(inst: StrategyInstance) => emit('start', inst)"
    @stop="(inst: StrategyInstance) => emit('stop', inst)"
    @logs="(inst: StrategyInstance) => emit('logs', inst)"
    @refresh-universe="(id: string) => emit('refresh-universe', id)"
  />
</template>

<style scoped>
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
</style>
