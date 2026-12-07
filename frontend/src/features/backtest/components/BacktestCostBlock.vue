<script setup lang="ts">
/** 回测成本折叠块（F5-B2）：profile 版本、费用、校准说明；旧任务明确“未记录”。 */

import { NCollapse, NCollapseItem, NTag, NTooltip } from "naive-ui";
import type { BacktestCost } from "../../../api/backtest";
import {
  brokerPerLotText,
  commissionModeLabel,
  costCalibrationText,
  costCalibrationTone,
  costMoneyText,
  costPct,
  costSourceText,
  costValue,
  slippageSummary,
} from "../lib/cost_display";

defineProps<{ cost: BacktestCost | null }>();
</script>

<template>
  <n-collapse class="cost-collapse" :default-expanded-names="['cost']" data-testid="backtest-cost-block">
    <n-collapse-item title="成本" name="cost">
      <div v-if="!cost" class="cost-legacy cost-warn" data-testid="backtest-cost-legacy">
        旧成本口径（未记录），不可横向比较
      </div>
      <template v-else>
        <div class="cost-profiles" data-testid="backtest-cost-profiles">
          <n-tooltip
            v-for="profile in cost.profile_versions"
            :key="`${profile.symbol}-${profile.version}`"
            trigger="hover"
            placement="top"
          >
            <template #trigger>
              <n-tag
                size="small"
                :bordered="false"
                :type="costCalibrationTone(profile.source)"
                data-testid="backtest-cost-profile"
                :data-source="profile.source"
              >
                {{ profile.symbol }} v{{ profile.version }} · {{ costCalibrationText(profile.source) }}
              </n-tag>
            </template>
            <div class="summary-tooltip">
              <div>来源 {{ costSourceText(profile.source) }}</div>
              <div>生效日 {{ profile.effective_from }}</div>
            </div>
          </n-tooltip>
          <span v-if="cost.profile_versions.length === 0" class="chart-note" data-testid="backtest-cost-profiles-empty">
            版本未记录
          </span>
        </div>

        <div class="cost-grid">
          <div class="cost-item" data-testid="backtest-cost-commission">
            <div class="cost-label">手续费合计</div>
            <div class="cost-value num">{{ costMoneyText(cost.commission_total) }}</div>
          </div>
          <div class="cost-item" data-testid="backtest-cost-slippage">
            <div class="cost-label">滑点</div>
            <div class="cost-value num">{{ slippageSummary(cost) }}</div>
          </div>
          <div class="cost-item" data-testid="backtest-cost-roll">
            <div class="cost-label">换月成本</div>
            <div class="cost-value num">{{ costMoneyText(cost.roll_cost) }}</div>
          </div>
          <div class="cost-item" data-testid="backtest-cost-margin-peak">
            <div class="cost-label">保证金峰值</div>
            <div class="cost-value num">{{ costMoneyText(cost.margin_peak) }}</div>
          </div>
          <div class="cost-item" data-testid="backtest-cost-margin-util">
            <div class="cost-label">峰值占比</div>
            <div class="cost-value num">{{ costPct(cost.margin_peak_utilization_pct) }}</div>
          </div>
          <div class="cost-item" data-testid="backtest-cost-margin-rejects">
            <div class="cost-label">保证金不足拒绝</div>
            <div class="cost-value num">{{ costValue(cost.margin_insufficient_rejects, 0) }}</div>
          </div>
        </div>

        <div class="cost-note" data-testid="backtest-cost-note">
          手续费 = 交易所标准（{{ commissionModeLabel(cost.commission_mode) }}）+ 每手加收
          {{ brokerPerLotText(cost.broker_per_lot_fee) }}。
        </div>
        <div
          class="cost-note"
          :class="cost.comparable ? 'text-flat' : 'cost-warn'"
          data-testid="backtest-cost-calibration"
        >
          {{ cost.comparable
            ? "费率来源为券商结算单（已校准），成本口径可用于实盘对照。"
            : "基准未校准：默认费率为交易所标准 + 券商加收估算，成本只用于相对比较，不代表实盘逐笔一致。" }}
        </div>
      </template>
    </n-collapse-item>
  </n-collapse>
</template>

<style scoped>
.cost-collapse { margin-top: 10px; }
.cost-profiles { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 10px; }
.cost-legacy { padding: 10px 12px; font-size: 12px; color: var(--text-tertiary); border: 1px dashed var(--border); border-radius: 8px; }
.cost-grid { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
.cost-item { padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; min-width: 0; }
.cost-label { font-size: 11px; color: var(--text-tertiary); white-space: nowrap; }
.cost-value { margin-top: 3px; font-size: 14px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cost-note { margin-top: 8px; font-size: 11px; color: var(--text-tertiary); line-height: 1.6; }
.cost-warn { color: var(--warn); }
@media (max-width: 1100px) { .cost-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
</style>
