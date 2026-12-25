<script setup lang="ts">
/** 策略详情「规则」Tab 的只读跟踪条件块：按版本冻结的自动跟踪条件展示。
 *
 *  只在当前选中版本为自动跟踪时渲染；不提供条件编辑或手动订阅入口。
 *  跟踪条件摘要、评估与生效说明、含门槛组时的权限提示与冻结说明同屏可见。
 */
import { computed } from "vue";
import { NAlert, NTag } from "naive-ui";
import type { StrategyDetail, StrategyVersion } from "../../../api/strategies";
import { policyForVersion } from "../../../lib/instanceUniverse";
import {
  ROLLING_EVALUATION_NOTE,
  ROLLING_FROZEN_NOTE,
  ROLLING_PERMISSION_NOTE,
  formatYiCompact,
  policyGroupsText,
  policyIncludesGate,
  rollingPolicySummary,
  type RollingUniversePolicy,
} from "../../../lib/rollingUniverse";

const props = defineProps<{ detail: StrategyDetail | null; version?: StrategyVersion | null }>();
const autoPolicy = computed<RollingUniversePolicy | null>(() => policyForVersion(props.version ?? props.detail));
const autoGate = computed(() => policyIncludesGate(autoPolicy.value));
</script>

<template>
  <section v-if="autoPolicy" class="auto-universe" data-testid="strategy-auto-universe">
    <div class="auto-universe-head">
      <span class="auto-universe-label">品种范围</span>
      <n-tag size="tiny" :bordered="false" type="info">自动跟踪</n-tag>
    </div>
    <div class="auto-universe-grid num">
      <div class="auto-universe-item">
        <span class="auto-universe-k">准入分组</span>
        <span>{{ policyGroupsText(autoPolicy) }}</span>
      </div>
      <div class="auto-universe-item">
        <span class="auto-universe-k">统计窗口</span>
        <span>最近 {{ autoPolicy.window_trading_days }} 个交易日</span>
      </div>
      <div class="auto-universe-item">
        <span class="auto-universe-k">日均成交额门槛</span>
        <span>≥ {{ formatYiCompact(autoPolicy.min_avg_turnover_yuan) }} 亿元</span>
      </div>
      <div class="auto-universe-item">
        <span class="auto-universe-k">评估与生效</span>
        <span>{{ ROLLING_EVALUATION_NOTE }}</span>
      </div>
    </div>
    <div class="auto-universe-summary">{{ rollingPolicySummary(autoPolicy) }}</div>
    <n-alert v-if="autoGate" type="warning" :bordered="false" class="auto-universe-alert" data-testid="strategy-auto-gate-warning">{{
      ROLLING_PERMISSION_NOTE
    }}</n-alert>
    <div class="auto-universe-frozen">{{ ROLLING_FROZEN_NOTE }}</div>
  </section>
</template>

<style scoped>
.auto-universe {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-surface-2);
}
.auto-universe-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.auto-universe-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}
.auto-universe-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 6px 14px;
}
.auto-universe-item {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
  word-break: break-word;
}
.auto-universe-k {
  font-size: 11px;
  color: var(--text-tertiary);
}
.auto-universe-summary {
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  word-break: break-word;
}
.auto-universe-alert {
  margin: 0;
}
.auto-universe-frozen {
  font-size: 11px;
  color: var(--text-tertiary);
}
@media (max-width: 760px) {
  .auto-universe-grid {
    grid-template-columns: 1fr;
  }
}
</style>
